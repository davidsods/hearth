# Chat turn handlers (hearth-nb)

`hearth_nb.app.chat()` runs an ordered **handler pipeline** (HEA-241). Each inbound message builds one `TurnContext`, opens a single local trace, then walks handlers until one returns a reply.

## Layout

| Path | Role |
|------|------|
| `hearth_nb/turn/context.py` | `TurnContext` — settings, route, registry, trace hooks, per-turn mutable fields |
| `hearth_nb/turn/protocol.py` | `Handler` protocol and `HandlerResult` |
| `hearth_nb/turn/registry.py` | Ordered `registered_handlers()` list |
| `hearth_nb/turn/completion.py` | `complete_handler_path()` — finalize, trace, `/why`, history, ContextVar cleanup |
| `hearth_nb/turn/handlers/` | One module per handler |

Do **not** add shortcut branches to `app.py`. Add a handler module and register it in `registry.py`.

## Handler contract

```python
class Handler(Protocol):
    @property
    def name(self) -> str: ...

    def match(self, ctx: TurnContext) -> bool: ...

    async def handle(self, ctx: TurnContext) -> HandlerResult | None: ...
```

- `match` is cheap when possible; return `True` only when this handler should run at its slot.
- `handle` returns `None` to fall through to the next handler (setup hooks only).
- Returning `HandlerResult` ends the turn; `complete_handler_path` runs sanitize (when configured), writes the trace, records `/why` provenance, appends thread history, and resets turn `ContextVar`s.

The last handler is always `agent_loop`, which runs the nanobot `AgentRunner` path.

## Add a feature

1. Create `hearth_nb/turn/handlers/my_feature.py` implementing `Handler`.
2. Insert the class in `hearth_nb/turn/registry.py` at the correct priority (before `agent_loop`, after more specific shortcuts).
3. Add a focused test under `hearth-nb/tests/` (match/handle + trace/`/why` if the path can complete without the model).
4. Enable new non-safety features by default once their own eval passes on current main. Keep safety-path features disabled by default pending Forge safety review. See the [merge gate](merge-gate.md).

## Order (pinned by tests)

See `HANDLER_ORDER` in `hearth_nb/turn/registry.py`. Changing order is intentional — update `test_hea241_handler_pipeline.py` when you reorder.
