"""Local, account-bound records of provider billing controls."""

from dataclasses import dataclass
from enum import StrEnum
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile

from .providers import DELEGATE_LABELS


class BillingState(StrEnum):
    AUTOMATIC = "automatic"
    USER_CONFIRMED = "user_confirmed"
    UNVERIFIED = "unverified"
    PAID_ENABLED = "paid_enabled"


BILLING_LABELS = {
    BillingState.AUTOMATIC: "自動確認済み",
    BillingState.USER_CONFIRMED: "利用者確認済み",
    BillingState.UNVERIFIED: "未確認",
    BillingState.PAID_ENABLED: "追加課金有効",
}


def account_key(account):
    if not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}", account):
        raise ValueError("アカウント名が不正です")
    return account.lower()


@dataclass(frozen=True)
class Confirmation:
    account: str
    state: BillingState


class BillingSettings:
    def __init__(self, directory=None):
        if directory is None:
            config = os.environ.get("XDG_CONFIG_HOME")
            base = Path(config) if config and Path(config).is_absolute() else Path.home() / ".config"
            directory = base / "agent-compass" / "billing"
        self.directory = directory

    def path(self, provider):
        if provider not in DELEGATE_LABELS:
            raise ValueError("不明なProviderです")
        return self.directory / f"{provider}.json"

    def read(self, provider):
        try:
            fd = os.open(self.path(provider), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, encoding="utf-8") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise ValueError("課金防止設定は所有者のみが読み書きできる必要があります")
            data = json.loads(stream.read(4096))
        if not isinstance(data, dict):
            raise ValueError("課金防止設定の形式が不正です")
        state = BillingState(data.get("state"))
        if state not in (BillingState.USER_CONFIRMED, BillingState.PAID_ENABLED):
            raise ValueError("ローカル設定には利用者申告のみ保存できます")
        return Confirmation(account_key(data.get("account")), state)

    def save(self, provider, account, state):
        destination = self.path(provider)
        account = account_key(account)
        if state not in (BillingState.USER_CONFIRMED, BillingState.PAID_ENABLED):
            raise ValueError("ローカル設定には利用者申告のみ保存できます")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump({"account": account, "state": state}, stream)
                stream.close()
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)

    def revoke(self, provider):
        self.path(provider).unlink(missing_ok=True)

    def effective(self, provider, account, automatic=BillingState.UNVERIFIED):
        if account is None:
            return BillingState.UNVERIFIED
        try:
            expected = account_key(account)
            record = self.read(provider)
        except (OSError, ValueError):
            return BillingState.UNVERIFIED
        local = record.state if record and record.account == expected else BillingState.UNVERIFIED
        if BillingState.PAID_ENABLED in (automatic, local):
            return BillingState.PAID_ENABLED
        return BillingState.AUTOMATIC if automatic == BillingState.AUTOMATIC else local
