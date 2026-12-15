"""RAM-tier context windows and idempotent Hearth Ollama model variants."""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass

# (minimum RAM GiB inclusive, num_ctx) — first matching tier from the top.
RAM_NUM_CTX_TIERS: tuple[tuple[int, int], ...] = (
    (48, 32768),
    (24, 16384),
    (16, 8192),
    (0, 4096),
)

_MODELFILE_FROM = re.compile(r"^FROM\s+(\S+)\s*$", re.MULTILINE | re.IGNORECASE)
_MODELFILE_NUM_CTX = re.compile(
    r"^PARAMETER\s+num_ctx\s+(\d+)\s*$", re.MULTILINE | re.IGNORECASE
)


@dataclass(frozen=True)
class HearthModelPlan:
    """Resolved model name and context for install / daemon."""

    base_model: str
    variant_name: str
    run_model: str
    num_ctx: int
    use_variant: bool


def num_ctx_for_ram_gb(ram_gb: int) -> int:
    """Pick Ollama num_ctx from installed RAM (GiB)."""
    for min_gb, ctx in RAM_NUM_CTX_TIERS:
        if ram_gb >= min_gb:
            return ctx
    return 4096


def hearth_variant_name(base_model: str) -> str:
    """Derive the Hearth Modelfile variant tag from a base model name."""
    safe = base_model.replace("/", "-").replace(":", "-")
    return f"hearth-{safe}"


def modelfile_text(*, base_model: str, num_ctx: int) -> str:
    return f"FROM {base_model}\n\nPARAMETER num_ctx {num_ctx}\n"


def parse_modelfile(modelfile: str) -> tuple[str | None, int | None]:
    """Return (FROM model, num_ctx) from `ollama show --modelfile` output."""
    from_match = _MODELFILE_FROM.search(modelfile)
    ctx_match = _MODELFILE_NUM_CTX.search(modelfile)
    base = from_match.group(1) if from_match else None
    num_ctx = int(ctx_match.group(1)) if ctx_match else None
    return base, num_ctx


def modelfile_matches(*, modelfile: str, base_model: str, num_ctx: int) -> bool:
    base, ctx = parse_modelfile(modelfile)
    return base == base_model and ctx == num_ctx


def plan_hearth_model(
    *,
    base_model: str,
    ram_gb: int | None = None,
    num_ctx: int | None = None,
    skip_variant: bool = False,
    explicit_model: str | None = None,
) -> HearthModelPlan:
    """Compute which Ollama model name and num_ctx Hearth should use."""
    base = (base_model or "llama3.2").strip()
    variant = hearth_variant_name(base)
    resolved_ram = 0 if ram_gb is None else ram_gb
    resolved_ctx = num_ctx if num_ctx is not None else num_ctx_for_ram_gb(resolved_ram)

    if skip_variant:
        run = (explicit_model or base).strip()
        return HearthModelPlan(
            base_model=base,
            variant_name=variant,
            run_model=run,
            num_ctx=resolved_ctx,
            use_variant=False,
        )

    return HearthModelPlan(
        base_model=base,
        variant_name=variant,
        run_model=variant,
        num_ctx=resolved_ctx,
        use_variant=True,
    )


def detect_mac_ram_gb() -> int:
    """Best-effort RAM GiB on macOS (`sysctl hw.memsize`). Returns 0 when unknown."""
    try:
        raw = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        mem_bytes = int(raw)
        return mem_bytes // 1024 // 1024 // 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def _ollama_show_modelfile(model: str) -> str | None:
    try:
        return subprocess.check_output(
            ["ollama", "show", model, "--modelfile"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return None


def _ollama_pull(model: str) -> None:
    subprocess.check_call(["ollama", "pull", model])


def _ollama_create(variant: str, body: str) -> None:
    proc = subprocess.run(
        ["ollama", "create", variant, "-f", "-"],
        input=body,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"ollama create {variant} failed: {proc.stderr.strip() or proc.stdout}"
        )


def ensure_hearth_variant_on_disk(
    plan: HearthModelPlan,
    *,
    pull_base: bool = True,
) -> bool:
    """
  Ensure the Hearth variant exists with the planned num_ctx.

  Returns True when `ollama create` ran; False when existing model was already correct.
  """
    if not plan.use_variant:
        if pull_base and plan.run_model != plan.base_model:
            _ollama_pull(plan.run_model)
        elif pull_base:
            _ollama_pull(plan.base_model)
        return False

    existing = _ollama_show_modelfile(plan.variant_name)
    if existing and modelfile_matches(
        modelfile=existing,
        base_model=plan.base_model,
        num_ctx=plan.num_ctx,
    ):
        return False

    if pull_base:
        _ollama_pull(plan.base_model)

    body = modelfile_text(base_model=plan.base_model, num_ctx=plan.num_ctx)
    _ollama_create(plan.variant_name, body)
    return True


def _cli_ensure() -> int:
    import os

    base = os.environ.get("HEARTH_OLLAMA_BASE_MODEL", "llama3.2").strip()
    skip = os.environ.get("HEARTH_OLLAMA_SKIP_VARIANT", "0") == "1"
    explicit = os.environ.get("HEARTH_OLLAMA_MODEL", "").strip() or None
    ram_env = os.environ.get("HEARTH_INSTALL_RAM_GB", "").strip()
    ram = int(ram_env) if ram_env.isdigit() else detect_mac_ram_gb()
    ctx_override = os.environ.get("HEARTH_OLLAMA_NUM_CTX", "").strip()
    num_ctx = int(ctx_override) if ctx_override.isdigit() else None

    plan = plan_hearth_model(
        base_model=base,
        ram_gb=ram,
        num_ctx=num_ctx,
        skip_variant=skip,
        explicit_model=explicit,
    )
    rebuilt = ensure_hearth_variant_on_disk(plan)
    # Line 1: model for daemon, line 2: num_ctx, line 3: rebuilt flag
    print(plan.run_model)
    print(plan.num_ctx)
    print("1" if rebuilt else "0")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] not in ("ensure", "plan"):
        print(
            "usage: python -m hearth_daemon.ollama_context ensure|plan",
            file=sys.stderr,
        )
        return 2
    if args[0] == "plan":
        import json
        import os

        base = os.environ.get("HEARTH_OLLAMA_BASE_MODEL", "llama3.2")
        ram = detect_mac_ram_gb()
        plan = plan_hearth_model(
            base_model=base,
            ram_gb=ram,
            skip_variant=os.environ.get("HEARTH_OLLAMA_SKIP_VARIANT", "0") == "1",
            explicit_model=os.environ.get("HEARTH_OLLAMA_MODEL"),
        )
        print(
            json.dumps(
                {
                    "base_model": plan.base_model,
                    "variant_name": plan.variant_name,
                    "run_model": plan.run_model,
                    "num_ctx": plan.num_ctx,
                    "use_variant": plan.use_variant,
                    "ram_gb": ram,
                }
            )
        )
        return 0
    return _cli_ensure()


if __name__ == "__main__":
    raise SystemExit(main())