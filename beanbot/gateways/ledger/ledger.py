"""Ledger：单本账本的读取、预览与串行写入。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import subprocess
from collections import OrderedDict
from collections.abc import Callable, Iterable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar, cast

from beancount import loader
from beancount.core import data
from beancount.core.amount import Amount
from beancount.core.number import D
from beancount.parser.printer import EntryPrinter

from beanbot.config import Settings
from beanbot.exceptions import AccountNotFound, LedgerWriteConflict, NotFound
from beanbot.gateways.ledger.accounts import account_matches, normalize_prefix
from beanbot.gateways.ledger.ids import decode_transaction_id, encode_transaction_id
from beanbot.gateways.ledger.inputs import TransactionInput
from beanbot.gateways.ledger.periods import (
    BUDGET_PERIODS,
    period_bounds,
)
from beanbot.gateways.ledger.periods import (
    today as _today,
)
from beanbot.gateways.ledger.repo import (
    commit_only,
    git,
    init_repo,
    ledger_root,
    scaffold_ledger,
)

K = TypeVar("K")


class Ledger:
    def __init__(self, root: Path, user_id: str, context_lines: int = 5):
        self.root = root.resolve()
        self.user_id = user_id
        self.context_lines = context_lines
        self._lock = asyncio.Lock()
        self.reload()

    def reload(self) -> None:
        self._entries, self.errors, self.options = loader.load_file(
            str(self.root / "main.bean")
        )
        self._printer = EntryPrinter(dcontext=self.options.get("dcontext"))

    @property
    def accounts(self) -> set[str]:
        return {
            entry.account for entry in self._entries if isinstance(entry, data.Open)
        }

    def accounts_with_names(self) -> list[tuple[str, str | None]]:
        return sorted(
            (entry.account, (entry.meta or {}).get("name"))
            for entry in self._entries
            if isinstance(entry, data.Open)
        )

    @property
    def parent_accounts(self) -> set[str]:
        """下面还有已开户子账户的汇总账户，只挂预算、出报表，不能直接记账（ADR 0016）。"""
        accounts = self.accounts
        return {
            account
            for account in accounts
            if any(other.startswith(account + ":") for other in accounts)
        }

    def postable_accounts_with_names(self) -> list[tuple[str, str | None]]:
        """可以直接记账的账户：已开户且不是汇总账户。"""
        parents = self.parent_accounts
        return [item for item in self.accounts_with_names() if item[0] not in parents]

    @property
    def transactions(self) -> list[data.Transaction]:
        return [entry for entry in self._entries if isinstance(entry, data.Transaction)]

    def transaction_history(self) -> list[tuple[str, str, str]]:
        history: list[tuple[str, str, str]] = []
        for transaction in self.transactions:
            postings = transaction.postings
            if len(postings) != 2 or any(
                p.account.startswith("Equity:") or p.units is None or p.cost or p.price
                for p in postings
            ):
                continue
            source = next(
                (
                    p
                    for p in postings
                    if p.units and p.units.number is not None and p.units.number < 0
                ),
                None,
            )
            target = next(
                (
                    p
                    for p in postings
                    if p.units and p.units.number is not None and p.units.number > 0
                ),
                None,
            )
            if (
                source
                and target
                and source.units
                and target.units
                and source.units.currency == target.units.currency
            ):
                history.append(
                    (
                        transaction.payee or transaction.narration or "",
                        source.account,
                        target.account,
                    )
                )
        return history

    def query_transactions(
        self,
        start: date,
        end: date,
        account_prefix: str | None = None,
        payee: str | None = None,
        limit: int = 100,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
        group_by: str = "none",
        order_by: str = "date",
    ) -> list[dict]:
        account_prefix = normalize_prefix(account_prefix)
        result: list[dict[str, Any]] = []
        for transaction in reversed(self.transactions):
            if not start <= transaction.date <= end:
                continue
            if payee and payee.casefold() not in (transaction.payee or "").casefold():
                continue
            postings = [
                posting
                for posting in transaction.postings
                if account_matches(posting.account, account_prefix)
            ]
            if account_prefix and not postings:
                continue
            amounts = [
                abs(cast(Decimal, posting.units.number))
                for posting in transaction.postings
                if posting.units
            ]
            transaction_amount = max(amounts, default=Decimal())
            if min_amount is not None and transaction_amount < min_amount:
                continue
            if max_amount is not None and transaction_amount > max_amount:
                continue
            result.append(
                {
                    "id": self.transaction_id(transaction),
                    "date": transaction.date.isoformat(),
                    "payee": transaction.payee,
                    "narration": transaction.narration,
                    "tags": sorted(transaction.tags or ()),
                    "amount": str(transaction_amount),
                    "currency": self.operating_currency,
                    "postings": [
                        {
                            "account": posting.account,
                            "amount": str(posting.units.number)
                            if posting.units
                            else None,
                            "currency": posting.units.currency
                            if posting.units
                            else None,
                        }
                        for posting in postings
                    ],
                }
            )
            # 分组要算全部匹配的合计，只有按日期列明细时才能提前截断
            if order_by == "date" and group_by == "none" and len(result) >= limit:
                break
        if order_by == "amount_desc" and group_by == "none":
            # 先全量排序再截取，否则只是在最近 limit 笔里挑最大
            result = sorted(
                result, key=lambda row: Decimal(row["amount"]), reverse=True
            )[:limit]
        if group_by != "none":
            grouped: dict[str, Decimal] = {}
            for row in result:
                if group_by == "day":
                    key = row["date"]
                elif group_by == "month":
                    key = row["date"][:7]
                elif group_by == "payee":
                    key = row["payee"] or ""
                else:
                    key = row["postings"][0]["account"] if row["postings"] else ""
                values = [
                    abs(Decimal(item["amount"]))
                    for item in row["postings"]
                    if item["amount"]
                ]
                grouped[key] = grouped.get(key, Decimal()) + max(
                    values, default=Decimal()
                )
            if group_by != "account":
                return [
                    {"group": key, "amount": str(amount)}
                    for key, amount in sorted(grouped.items())
                ]
            names = dict(self.accounts_with_names())
            return [
                {
                    "group": key,
                    "display_name": names.get(key) or key,
                    "amount": str(amount),
                }
                for key, amount in sorted(grouped.items())
            ]
        return result

    def balances(
        self, prefix: str = "", as_of: date | None = None
    ) -> dict[str, dict[str, str]]:
        totals: dict[str, dict[str, Decimal]] = {}
        for transaction in self.transactions:
            if as_of and transaction.date > as_of:
                continue
            for posting in transaction.postings:
                if not account_matches(posting.account, prefix) or not posting.units:
                    continue
                currencies = totals.setdefault(posting.account, {})
                number = cast(Decimal, posting.units.number)
                currencies[posting.units.currency] = (
                    currencies.get(posting.units.currency, Decimal()) + number
                )
        return {
            account: {currency: str(amount) for currency, amount in values.items()}
            for account, values in totals.items()
        }

    def budgets(self) -> list[dict]:
        """每个账户取生效日期最新的那条预算；周期改了也只有最新一条算数（ADR-0008）。"""
        latest: dict[str, dict] = {}
        for entry in self._entries:
            if (
                not isinstance(entry, data.Custom)
                or entry.type != "budget"
                or len(entry.values) < 3
            ):
                continue
            account_value, period_value, amount_value = (
                getattr(item, "value", item) for item in entry.values[:3]
            )
            account = str(account_value)
            period = str(period_value)
            amount = getattr(amount_value, "number", D("0"))
            currency = getattr(amount_value, "currency", "CNY")
            value = {
                "account": account,
                "period": period,
                "amount": str(amount),
                "currency": currency,
                "effective_date": entry.date.isoformat(),
            }
            if (
                account not in latest
                or value["effective_date"] > latest[account]["effective_date"]
            ):
                latest[account] = value
        return sorted(latest.values(), key=lambda item: item["account"])

    @property
    def operating_currency(self) -> str:
        currencies = self.options.get("operating_currency")
        return currencies[0] if currencies else "CNY"

    def _fold_postings(
        self,
        start: date,
        end: date,
        key: Callable[[data.Transaction, data.Posting], K],
        prefix: str | tuple[str, ...] = "",
    ) -> dict[K, Decimal]:
        """区间内按 key 汇总本位币记账额；金额保持符号，退款才能把支出冲回去。"""
        totals: dict[K, Decimal] = {}
        currency = self.operating_currency
        for transaction in self.transactions:
            if not start <= transaction.date <= end:
                continue
            for posting in transaction.postings:
                if not posting.units or posting.units.currency != currency:
                    continue
                if not posting.account.startswith(prefix):
                    continue
                bucket = key(transaction, posting)
                totals[bucket] = totals.get(bucket, Decimal()) + cast(
                    Decimal, posting.units.number
                )
        return totals

    def expense_totals(self, start: date, end: date) -> dict[str, Decimal]:
        """区间内按支出账户汇总的净支出。"""
        return self._fold_postings(
            start, end, lambda _, posting: posting.account, "Expenses:"
        )

    def payee_expenses(self, start: date, end: date) -> dict[str, Decimal]:
        """按收款方原文汇总净支出，复用分类合计的分录行口径。"""
        totals = self._fold_postings(
            start, end, lambda transaction, _: transaction.payee or "", "Expenses:"
        )
        return {payee: amount for payee, amount in totals.items() if payee}

    def monthly_expenses(self, start: date, end: date) -> dict[str, Decimal]:
        """区间内按 YYYY-MM 汇总的净支出，用于趋势图。"""
        return self._fold_postings(
            start,
            end,
            lambda transaction, _: transaction.date.strftime("%Y-%m"),
            "Expenses:",
        )

    def monthly_movement(
        self, start: date, end: date, prefixes: tuple[str, ...]
    ) -> dict[tuple[str, str], Decimal]:
        """区间内按 (YYYY-MM, 账户) 汇总的本位币发生额，收支表的矩阵由此推出。"""
        return self._fold_postings(
            start,
            end,
            lambda transaction, posting: (
                transaction.date.strftime("%Y-%m"),
                posting.account,
            ),
            prefixes,
        )

    def skipped_currencies(
        self, start: date, end: date, prefixes: tuple[str, ...]
    ) -> list[str]:
        """区间内因不是本位币而没被汇总的分录行币种，去重排序。"""
        currency = self.operating_currency
        return sorted(
            {
                posting.units.currency
                for transaction in self.transactions
                if start <= transaction.date <= end
                for posting in transaction.postings
                if posting.units
                and posting.units.currency != currency
                and posting.account.startswith(prefixes)
            }
        )

    def movement(self, start: date, end: date) -> dict[str, Decimal]:
        """区间内每个账户的净变动；全区间即为余额。"""
        return self._fold_postings(start, end, lambda _, posting: posting.account)

    def budget_status(self, today: date | None = None) -> list[dict]:
        """每条预算按自身周期统计已用与剩余，与页面选择的时间范围无关。"""
        today = today or date.today()
        names = dict(self.accounts_with_names())
        rows: list[dict] = []
        for budget in self.budgets():
            start, end = period_bounds(budget["period"], today)
            totals = self.expense_totals(start, end)
            used = sum(
                (
                    amount
                    for account, amount in totals.items()
                    if account == budget["account"]
                    or account.startswith(budget["account"] + ":")
                ),
                Decimal(),
            )
            rows.append(
                budget
                | {
                    "display_name": names.get(budget["account"]) or budget["account"],
                    "used": str(used),
                    "remaining": str(Decimal(budget["amount"]) - used),
                    "window": {"start": start.isoformat(), "end": end.isoformat()},
                }
            )
        return rows

    # ---------------------------------------------------------------- 定位分录

    def _digest(self, entry: data.Directive) -> str:
        """对规范渲染文本取摘要，跟源文件的缩进、空行风格无关。"""
        return hashlib.sha256(self.render_entry(entry).encode("utf-8")).hexdigest()[:8]

    def _relative(self, filename: str) -> str:
        return Path(filename).resolve().relative_to(self.root).as_posix()

    def transaction_id(self, entry: data.Transaction) -> str:
        meta = entry.meta or {}
        return encode_transaction_id(
            self._relative(meta["filename"]), int(meta["lineno"]), self._digest(entry)
        )

    def find(self, transaction_id: str) -> data.Transaction:
        """按 id 找回那一笔；账本变过（摘要对不上）就报冲突而不是删错行。"""
        relative, lineno, digest = decode_transaction_id(transaction_id)
        target = (self.root / relative).resolve()
        if not target.is_relative_to(self.root):
            raise NotFound("交易不在这本账本里")
        for entry in self.transactions:
            meta = entry.meta or {}
            if not meta.get("filename") or int(meta.get("lineno", 0)) != lineno:
                continue
            if Path(meta["filename"]).resolve() != target:
                continue
            if self._digest(entry) != digest:
                raise LedgerWriteConflict("这笔交易已经变了，请刷新后重试")
            return entry
        raise NotFound("找不到这笔交易")

    def _source_block(self, entry: data.Directive) -> tuple[Path, int, int]:
        """分录在源文件里占据的行区间（0-based，右开），末尾空行不算。"""
        meta = entry.meta or {}
        path = Path(meta["filename"]).resolve()
        start = int(meta["lineno"]) - 1
        following = [
            int((other.meta or {}).get("lineno", 0)) - 1
            for other in self._entries
            if (other.meta or {}).get("filename")
            and Path(other.meta["filename"]).resolve() == path
            and int((other.meta or {}).get("lineno", 0)) - 1 > start
        ]
        lines = path.read_text(encoding="utf-8").splitlines()
        end = min(following) if following else len(lines)
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        return path, start, end

    def transaction_source(self, transaction_id: str) -> dict:
        """删除确认弹窗要展示的账本原文。"""
        entry = self.find(transaction_id)
        path, start, end = self._source_block(entry)
        lines = path.read_text(encoding="utf-8").splitlines()
        return {
            "file": self._relative(str(path)),
            "start_line": start + 1,
            "end_line": end,
            "text": "\n".join(lines[start:end]),
        }

    # ---------------------------------------------------------------- 写入预览

    def _duplicates(self, batch: Iterable[TransactionInput]) -> list[dict]:
        """同一天、同一收款方、同一金额——多半是重复记账或者导入重了。"""
        warnings: list[dict] = []
        for candidate in batch:
            for existing in self.transactions:
                if existing.date != candidate.date:
                    continue
                if (existing.payee or "") != candidate.payee:
                    continue
                amounts = {
                    abs(cast(Decimal, posting.units.number))
                    for posting in existing.postings
                    if posting.units
                }
                if candidate.amount in amounts:
                    warnings.append(
                        {
                            "level": "warn",
                            "text": f"与 {existing.date.isoformat()} 另一笔 "
                            f"{candidate.amount} 相似，疑似重复",
                        }
                    )
                    break
        return warnings

    def target_file(self, today: date | None = None) -> Path:
        """按写入当天决定落到哪个月的文件，不能在 bootstrap 时算死。"""
        current = today or _today()
        directory = Path(str(current.year))
        if (self.root / directory / "0-default").is_dir():
            directory /= "0-default"
        return directory / f"{current.month:02d}-expenses.bean"

    def _preview_position(self, relative: Path) -> dict:
        """上文包含追加时的分隔空行，使原文与新增行的行号连续。"""
        target = self.root / relative
        existing = target.read_text(encoding="utf-8") if target.exists() else ""
        before = (existing + "\n").splitlines() if existing else []
        start = max(0, len(before) - self.context_lines)
        if self.context_lines and not any(line.strip() for line in before[start:]):
            start = next((i for i in range(start - 1, -1, -1) if before[i].strip()), 0)
        return {
            "insert_at_line": existing.count("\n") + (2 if existing else 1),
            "context_before": before[start:] if self.context_lines else [],
        }

    def preview(
        self, transactions: Iterable[TransactionInput], today: date | None = None
    ) -> dict:
        """渲染将要写入的文本与校验结果，一个字节都不落盘（ADR 0012）。"""
        self.reload()
        batch = self._validate(transactions)
        if not batch:
            raise LedgerWriteConflict("交易批次不能为空")
        relative = self.target_file(today)
        rendered = [self.render_transaction(transaction) for transaction in batch]
        text = "\n\n".join(rendered)
        return {
            "kind": "record",
            "file": relative.as_posix(),
            **self._preview_position(relative),
            "entries": rendered,
            "text": text,
            "added_lines": text.split("\n"),
            "balanced": True,
            "validations": [
                {"level": "ok", "text": "借贷相抵为 0"},
                {"level": "ok", "text": "账户已在 open 指令中声明"},
                *self._duplicates(batch),
            ],
        }

    def budget_line(
        self,
        account: str,
        amount: Decimal,
        period: str = "monthly",
        effective_date: date | None = None,
        currency: str = "CNY",
    ) -> str:
        return (
            f'{(effective_date or _today()).isoformat()} custom "budget" '
            f'{account} "{period}" {amount:.2f} {currency}'
        )

    def preview_budget(
        self,
        account: str,
        amount: Decimal,
        period: str = "monthly",
        effective_date: date | None = None,
        currency: str = "CNY",
    ) -> dict:
        self.reload()
        self._validate_budget(account, amount, period)
        line = self.budget_line(account, amount, period, effective_date, currency)
        current = next(
            (
                budget
                for budget in self.budgets()
                if budget["account"] == account and budget["period"] == period
            ),
            None,
        )
        validations = [{"level": "ok", "text": "账户已在 open 指令中声明"}]
        if current:
            validations.append(
                {
                    "level": "warn",
                    "text": f"当前生效的是 {current['amount']} {current['currency']}，"
                    f"这条会从 {(effective_date or _today()).isoformat()} 起覆盖它",
                }
            )
        return {
            "kind": "budget",
            "account": account,
            "file": "budgets.bean",
            **self._preview_position(Path("budgets.bean")),
            "entries": [line],
            "text": line,
            "added_lines": [line],
            "balanced": True,
            "validations": validations,
        }

    # ------------------------------------------------------------------ 删除

    async def delete(self, transaction_id: str) -> dict:
        """从账本原文里移除整笔交易并提交。这是唯一一处读—改—写（ADR 0013）。"""
        async with self._lock:
            entry = self.find(transaction_id)
            path, start, end = self._source_block(entry)
            relative = self._relative(str(path))
            original = path.read_text(encoding="utf-8")
            lines = original.splitlines(keepends=True)
            removed = "".join(lines[start:end]).strip("\n")
            kept = "".join(lines[:start] + lines[end:])
            kept = re.sub(r"\n{3,}", "\n\n", kept).strip("\n")
            try:
                path.write_text(kept + "\n" if kept else "", encoding="utf-8")
                commit = await commit_only(
                    self.root,
                    f"LedgerSage: delete transaction {entry.date.isoformat()} "
                    f"{entry.payee or entry.narration}",
                    relative,
                )
            except (OSError, subprocess.CalledProcessError) as exc:
                path.write_text(original, encoding="utf-8")
                raise LedgerWriteConflict(f"删除失败：{exc}") from exc
            self.reload()
            return {
                "commit": commit,
                "file": relative,
                "removed_lines": end - start,
                "text": removed,
            }

    def render_entry(self, entry: data.Directive) -> str:
        """把账本里已有的分录渲染回规范文本。"""
        return self._printer(entry).strip()

    def render_transaction(
        self, transaction: TransactionInput, currency: str = "CNY"
    ) -> str:
        entry = data.Transaction(
            meta=data.new_metadata("<generated>", 0),
            date=transaction.date,
            flag="*",
            payee=transaction.payee,
            narration=transaction.narration,
            tags=frozenset(transaction.tags),
            links=frozenset(),
            postings=[
                data.Posting(
                    transaction.from_account,
                    Amount(-transaction.amount, currency),
                    None,
                    None,
                    None,
                    None,
                ),
                data.Posting(transaction.to_account, None, None, None, None, None),
            ],
        )
        return self._printer(entry).strip()

    def _validate(
        self, transactions: Iterable[TransactionInput]
    ) -> list[TransactionInput]:
        """在落盘前做检查: 每笔交易用到的两个账户都必须在账本里开过户，否则直接报错"""

        batch = list(transactions)
        accounts = self.accounts
        parents = self.parent_accounts
        # 遍历时同时拿到序号和元素, 序号从1 开始
        for index, transaction in enumerate(batch, 1):
            for field in ("from_account", "to_account"):
                account = getattr(transaction, field)
                if account not in accounts:
                    raise AccountNotFound(
                        f"第 {index} 笔的 {field} 账户不存在：{account}"
                    )
                if account in parents:
                    raise LedgerWriteConflict(
                        f"第 {index} 笔的 {account} 是汇总账户，请选择它下面的具体分类"
                    )
        return batch

    async def insert(
        self, transactions: Iterable[TransactionInput], today: date | None = None
    ) -> dict:
        """整批追加并提交；同一本账本的并发调用严格串行。"""
        async with self._lock:
            self.reload()
            batch = self._validate(transactions)
            if not batch:
                raise LedgerWriteConflict("交易批次不能为空")
            relative = self.target_file(today)
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            rendered = [self.render_transaction(transaction) for transaction in batch]
            before = target.stat().st_size if target.exists() else 0
            prefix = "\n" if before else ""
            try:
                with target.open("a", encoding="utf-8") as stream:
                    stream.write(prefix + "\n\n".join(rendered) + "\n")
                commit = await commit_only(
                    self.root,
                    f"LedgerSage: record {len(batch)} transaction(s)",
                    relative.as_posix(),
                )
            except (OSError, subprocess.CalledProcessError) as exc:
                if target.exists():
                    with target.open("r+b") as stream:
                        stream.truncate(before)
                raise LedgerWriteConflict(f"账本写入失败：{exc}") from exc
            self.reload()
            first_line = (
                target.read_text(encoding="utf-8")[:before].count("\n")
                + 1
                + bool(prefix)
            )
            return {
                "file": relative.as_posix(),
                "line": first_line,
                "commit": commit,
                "entries": rendered,
                "text": "\n\n".join(rendered),
            }

    async def undo(self, commit: str) -> dict:
        async with self._lock:
            try:
                resolved = await asyncio.to_thread(
                    git, self.root, "rev-parse", "--verify", f"{commit}^{{commit}}"
                )
                subject = await asyncio.to_thread(
                    git, self.root, "show", "-s", "--format=%s", resolved
                )
                # 改名前的账本里还留着 BeanChat 前缀的提交，同样允许撤销。
                if not subject.startswith(
                    tuple(
                        f"{name}: {action}"
                        for name in ("LedgerSage", "BeanChat")
                        for action in ("record", "set budget", "delete")
                    )
                ):
                    raise LedgerWriteConflict("只能撤销 LedgerSage 创建的提交")
                changed = (
                    await asyncio.to_thread(
                        git,
                        self.root,
                        "diff-tree",
                        "--no-commit-id",
                        "--name-only",
                        "-r",
                        resolved,
                    )
                ).splitlines()
                await asyncio.to_thread(
                    git, self.root, "revert", "--no-commit", resolved
                )
                await asyncio.to_thread(
                    git,
                    self.root,
                    "commit",
                    "-q",
                    "--only",
                    "-m",
                    f"LedgerSage: undo {resolved[:12]}",
                    "--",
                    *changed,
                )
            except subprocess.CalledProcessError as exc:
                raise LedgerWriteConflict("无法撤销该提交") from exc
            self.reload()
            return {"commit": resolved, "reverted": True}

    def _validate_budget(self, account: str, amount: Decimal, period: str) -> None:
        if account not in self.accounts:
            raise AccountNotFound(f"预算账户不存在：{account}")
        if amount <= 0:
            raise LedgerWriteConflict("预算金额必须大于零")
        if period not in BUDGET_PERIODS:
            raise LedgerWriteConflict("预算周期必须是 weekly、monthly 或 yearly")

    async def set_budget(
        self,
        account: str,
        amount: Decimal,
        period: str = "monthly",
        effective_date: date | None = None,
        currency: str = "CNY",
    ) -> dict:
        """追加一条预算指令到 budgets.bean 并提交 git，commit 失败时把文件截回原样。
        Args:
            account: 预算挂在哪个账户上，必须已开户
            amount: 预算金额，必须大于 0
            period: 预算周期，weekly / monthly / yearly
            effective_date: 生效日期，默认今天
            currency: 币种
        Returns:
            写入回执
            示例：{"commit": "a1b2c3d", "file": "budgets.bean", "line": '2026-12-09 custom "budget" Expenses:Food "monthly" 2000.00 CNY'}
        Raises:
            AccountNotFound: 账户不存在
            LedgerWriteConflict: 金额或周期不合法，或 git 提交失败
        """
        self._validate_budget(account, amount, period)
        # 加锁
        async with self._lock:
            target = self.root / "budgets.bean"
            line = (
                self.budget_line(account, amount, period, effective_date, currency)
                + "\n"
            )
            # 通过获取当前文件有多少字节，写坏了可以退回去
            before = target.stat().st_size if target.exists() else 0
            with target.open("a", encoding="utf-8") as stream:
                stream.write(("\n" if before else "") + line)
            try:
                commit = await commit_only(
                    self.root, f"LedgerSage: set budget for {account}", "budgets.bean"
                )
            except subprocess.CalledProcessError as exc:
                with target.open("r+b") as stream:
                    stream.truncate(before)
                raise LedgerWriteConflict("预算写入失败") from exc
            self.reload()
            return {"commit": commit, "file": "budgets.bean", "line": line.strip()}


class LedgerFactory:
    """按用户提供 Ledger 实例，并以 LRU 缓存复用已加载的账本。

    加载 Ledger 需要解析整套 Beancount 文件，开销较大；缓存容量由
    settings.ledger_cache_size 控制，超出时淘汰最久未使用的账本。
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self._cache: OrderedDict[str, Ledger] = OrderedDict()

    def get(self, user: dict) -> Ledger:
        """获取用户的账本，必要时初始化目录并加载。

        Args:
            user: 用户记录，至少包含 id；若带 ledger_path，
            则接管该路径下已有的账本，否则使用
            settings.ledger_root / <id>，不存在时自动创建。
                示例：{"id": "u1", "ledger_path": "/srv/books/alice"}。

        Returns:
            该用户的 Ledger 实例；命中缓存时直接复用。

        Raises:
            LedgerWriteConflict: 接管路径缺少 main.bean，或账本
            存在语法错误无法加载时抛出。
        """
        user_id = str(user["id"])
        if user_id in self._cache:
            ledger = self._cache.pop(user_id)
            self._cache[user_id] = ledger
            return ledger
        root = ledger_root(self.settings, user)
        if user.get("ledger_path"):
            if not (root / "main.bean").is_file():
                raise LedgerWriteConflict("接管路径缺少 main.bean")
            if not (root / ".git").is_dir():
                init_repo(root)
        elif not (root / "main.bean").exists():
            scaffold_ledger(root)
        ledger = Ledger(root, user_id, self.settings.ledger_context_lines)
        if ledger.errors:
            raise LedgerWriteConflict(f"账本无法加载：{ledger.errors[0]}")
        self._cache[user_id] = ledger
        while len(self._cache) > self.settings.ledger_cache_size:
            self._cache.popitem(last=False)
        return ledger
