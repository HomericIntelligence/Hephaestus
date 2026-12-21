# Model Configuration

Hephaestus accepts model names as strings. It does not maintain a model catalog
or translate model aliases. Configure an external inference service before you
use a model that requires one.

## Tool and model selection

Every agent-selectable flag uses the unified format `<agent>[:<model>[:<thinking>]]`.
An agent-only value keeps the provider defaults. A model selection carries an
optional free-form effort/thinking segment. Use `--agent` for the global
selection and one of the stage-specific flags — `--planner`, `--plan-reviewer`,
`--implementer`, `--implementation-reviewer`, `--merge-wait`, `--drive-green` —
to name the agent behind one step. The loop-category flags `--plan-agent`
(planner + plan-reviewer), `--impl-agent` (implementer + implementation-reviewer),
and `--cicd-agent` (merge-wait + drive-green) assign one selection to a whole
loop.

```text
--agent codex:gpt-6-astra:max
--agent codex:gpt-6-astra:max --implementation-reviewer claude:My-Review-Model
--agent opencode:IFM/K2-Horizon-0.9B:high
```

A step's selection comes from the first non-unset flag in this hierarchy:
its stage-specific flag, then its loop-category flag, then the global
`--agent`, then the selected tool's defaults. If you omit all flags,
Hephaestus uses its existing tool detection. Claude has preference when
available. Pi requires explicit selection and admission. If you omit the
model and thinking, the selected tool uses its configured model default.
Calls with a session lifecycle retain their recorded model and do not use
quota fallback.

Model spelling and case are preserved after whitespace handling. The final
nonempty colon segment in `MODEL[:EFFORT]` is the effort. Thus, a colon in a
model ID is ambiguous under this format. Use the `:default` suffix to select the applicable
tool default. The provider owns effort validation. Claude uses only the base
model; Codex receives reasoning effort; OpenCode receives a variant; Pi receives
thinking effort. The bounded Codex unsupported-effort retry remains available.

## Codex implementation

On `linux` hosts with machine `x86_64`, Codex implementation requires the
complete isolation adapter selection. See
[ADR-0086](adr/0086-mandatory-codex-isolation-enforcement.md). A selected
adapter uses private tool configuration. Omitted model and effort settings
use its defaults, without reading ambient Codex configuration. On other hosts,
the native runner uses its configured defaults when no complete adapter
selection is supplied. Set model and effort
explicitly when both paths must use the same selection. See
[ADR-0042](adr/0042-codex-implementation-process-boundary.md) for isolation,
[ADR-0043](adr/0043-optional-codex-adapter-until-production-ready.md) for the
prior selection decision, and
[ADR-0044](adr/0044-independent-tool-model-selection.md) for model selection.

## Migration from aliases

Former Hephaestus aliases are now literal model names. Replace `astra` with
`gpt-6-astra` when that is the required model. Replace other former aliases,
including `terra` and `k2-horizon-0.9`, with the exact IDs that your provider
accepts. Hephaestus does not translate names across providers or supply a model
from a difficulty label. Model names in the examples below are operator choices.

## OpenCode

Add an operator-local custom provider to `opencode.json`. Use the provider ID
`IFM` for the full model references in this example. Replace the
placeholders with private operator values.

```json
{
  "$schema": "https://opencode.ai/config.json",
  "model": "IFM/K2-Horizon-0.9B",
  "provider": {
    "IFM": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "IFM",
      "options": {
        "baseURL": "<private-provider-url>"
      },
      "models": {
        "K2-Horizon-0.9B": {
          "name": "K2-Horizon 0.9B",
          "variants": {
            "low": {"reasoningEffort": "low"},
            "medium": {"reasoningEffort": "medium"},
            "high": {"reasoningEffort": "high"},
            "xhigh": {"reasoningEffort": "xhigh"}
          }
        }
      }
    }
  }
}
```

If you omit all Hephaestus model options, OpenCode uses its configured model.
Hephaestus passes an explicit effort through `--variant`. OpenCode v1 applies
the variant only when its resolved model configuration defines that name. For
another value, OpenCode uses the base model options. Add a model variant to
`opencode.json` before you use a new provider effort through OpenCode.

## Pi

Add the provider and model to the operator-global
`~/.pi/agent/models.json` file. Do not put private provider configuration in
the repository.

```json
{
  "providers": {
    "IFM": {
      "baseUrl": "<private-provider-url>",
      "api": "openai-completions",
      "apiKey": "$IFM_API_KEY",
      "models": [
        {
          "id": "K2-Horizon-0.9B",
          "name": "K2-Horizon 0.9B",
          "reasoning": true,
          "contextWindow": 131072,
          "maxTokens": 32768,
          "thinkingLevelMap": {
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "xhigh"
          }
        }
      ]
    }
  }
}
```

Set the operator-global default in `~/.pi/agent/settings.json`:

```json
{
  "defaultProvider": "IFM",
  "defaultModel": "K2-Horizon-0.9B",
  "defaultThinkingLevel": "high"
}
```

If you omit all Hephaestus model options, Hephaestus reads these three fields.
It passes an explicit `IFM/K2-Horizon-0.9B` model and `high` thinking level to
Pi. It also binds both values to the private session fingerprint. Hephaestus
does not read project `.pi/settings.json` files.

Hephaestus passes an inline effort through `--thinking`. Pi owns validation,
fallback, and clamping for this value.

Pi automation still requires its package preflight and an external isolation
adapter. See [Private Pi Provider Setup](pi-private-provider.md).

## Server parser settings

K2-Horizon agent use requires the `k2_horizon` reasoning parser and tool-call
parser. For vLLM, also enable automatic tool choice. A typical external vLLM
command for the 0.9B model is:

```bash
vllm serve IFM/K2-Horizon-0.9B \
  --revision 9b9ec1f7e17f62ed218df542687a144116219d84 \
  --code-revision 9b9ec1f7e17f62ed218df542687a144116219d84 \
  --trust-remote-code \
  --dtype bfloat16 \
  --max-model-len 131072 \
  --reasoning-parser k2_horizon \
  --enable-auto-tool-choice \
  --tool-call-parser k2_horizon
```

The revision options pin the model files and remote code to one reviewed
commit. Review a new commit before you change both pins. Do not use a branch
name for these options.

The 0.9B checkpoint has a 128K context limit. Configure other limits from the
applicable model card and the available server resources.
