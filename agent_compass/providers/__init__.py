"""Provider-specific CLI adapters."""

DEFAULT_DELEGATE = "antigravity"
DELEGATE_LABELS = {DEFAULT_DELEGATE: "Antigravity", "copilot": "GitHub Copilot", "opencode": "OpenCode"}


DEFAULT_MAIN_PROVIDER = "codex"
PROVIDER_LABELS = {DEFAULT_MAIN_PROVIDER: "Codex", **DELEGATE_LABELS}


def validate_main_provider(provider):
    if provider not in PROVIDER_LABELS:
        raise ValueError("不明なメインAIです")
    return provider


class SelfDelegationError(ValueError):
    pass


def validate_delegate(main_provider, delegate):
    validate_main_provider(main_provider)
    if delegate == main_provider:
        raise SelfDelegationError("メインAI自身には委託できません")
