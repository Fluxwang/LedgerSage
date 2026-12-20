"""把一次图运行包装成可恢复、可持久化的 SSE 事件序列。

- session: 一个对话框(侧边栏里的一条对话), 用 thread_id 区分
- run: 一轮运行。用户发一条消息, Agent处理完, 就是一个run。一个session 里有很多run

runs 表的全部 5 种状态（均在 ChatService.stream 中写入）:
  • running：正在运行中（新建或恢复续跑时）
  • clarification：AI 信息不够，发起了追问并暂停，正等用户补充
  • success：完整跑完
  • interrupted：用户断开连接或服务崩溃中断
  • failed：报错，或追问超过 24 小时超时作废
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any

from langgraph.types import Command

from beanbot.services.agent.graph import AgentGraph
from beanbot.storage.database import Database, now


class ChatService:
    def __init__(self, database: Database, graph: AgentGraph, model_name: str):
        self.database = database
        self.graph = graph
        self.model_name = model_name

    async def stream(
        self, user: dict, thread_id: str, message: str
    ) -> AsyncIterator[dict]:
        graph_input: Any

        # 通过userid 和 thread_id 找到指定对话框, 每个对话框一个thread_id
        session = self.database.session(user["id"], thread_id, message)

        # 平时为 None；仅在 AI 追问暂停(收到 ask)时写入本次 run_id与时间，跑完或超时后清空
        # 用于判断本条消息是接着上次追问继续(Command(resume=...))，还是开启新的一轮运行
        active_run_id = session.get("active_run_id")
        pending_at = session.get("pending_at")  # 记录发起追问的时间点
        run: dict | None = None
        if active_run_id and pending_at:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(pending_at)
            if age <= timedelta(hours=24):
                runs = self.database.rows(
                    # 在建表时, 数据库保证每个 id 在表里唯一
                    "SELECT * FROM runs WHERE id=? AND user_id=?",
                    (active_run_id, user["id"]),
                )
                if runs:
                    run = runs[0]
                    self.database.execute(
                        "UPDATE runs SET status='running',updated_at=? WHERE id=?",
                        (now(), run["id"]),
                    )
            else:
                self.database.finish_run(
                    active_run_id,
                    "failed",
                    0,
                )
                self.database.execute(
                    "UPDATE sessions SET active_run_id=NULL,pending_at=NULL,last_active_at=? WHERE id=?",
                    (now(), session["id"]),
                )
                yield {
                    "type": "message",
                    "content": "上一次追问已超过 24 小时，本条消息将作为新的运行处理。",
                }
        if run is None:
            run = self.database.create_run(
                session, user["id"], self.model_name, message
            )
            graph_input = {
                "message": message,
                "history": [],
                "user": user,
                "run_id": run["id"],
                "bounce_count": 0,
            }
        else:
            graph_input = Command(resume=message)
        started = perf_counter()
        graph_thread_id = f"{user['id']}:{run['id']}"
        try:
            async for event in self.graph.stream(graph_input, graph_thread_id):
                event["run_id"] = run["id"]
                event["model"] = self.model_name
                event["total_ms"] = int((perf_counter() - started) * 1000)
                event["total_tokens"] = run.get("total_tokens", 0)
                yield event
                if event["type"] == "ask":
                    self.database.execute(
                        "UPDATE sessions SET active_run_id=?,pending_at=?,last_active_at=? WHERE id=?",
                        (run["id"], now(), now(), session["id"]),
                    )
                    self.database.finish_run(
                        run["id"],
                        "clarification",  # 待澄清/追问等待中
                        int((perf_counter() - started) * 1000),
                    )
                    return
            # async for 循环结束，没遇到ask, session 的追问标记清空
            self.database.execute(
                "UPDATE sessions SET active_run_id=NULL,pending_at=NULL,last_active_at=? WHERE id=?",
                (now(), session["id"]),
            )
            current = self.database.rows(
                "SELECT intent FROM runs WHERE id=?", (run["id"],)
            )[0]
            self.database.finish_run(
                run["id"],
                "success",
                int((perf_counter() - started) * 1000),
                current.get("intent"),
            )
            # 用户关掉页面或断开连接
        except asyncio.CancelledError:
            self.database.finish_run(
                run["id"], "interrupted", int((perf_counter() - started) * 1000)
            )
            # graph 里抛了异常
        except Exception:
            self.database.finish_run(
                run["id"], "failed", int((perf_counter() - started) * 1000)
            )
            raise
