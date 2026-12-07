# Regression eval case template

Copy this case into the relevant suite's `cases` list. Replace the ticket,
prompt, fixtures, and assertions with the bug's reproduction and expected behavior.

```yaml
  - name: heaNNN_short_slug
    inputs:
      prompt: What are the North Pier library's Friday hours?
      hermetic_search_urls:
        - https://library.example/north-pier/hours
      web_fixture_url: https://library.example/north-pier/hours
      web_fixture_html: "<p>North Pier library closes at 6 PM on Fridays.</p>"
    metadata:
      source: HEA-NNN
      area: tools
      require_tools:
        - search_web
      mock_call_tools: []
      mock_reply: The North Pier library closes at 6 PM on Fridays.
    evaluators:
      - ExpectedToolsCheck: {}
      - HearthBehaviorCheck:
          rule: web_search_sources
          require_substrings:
            - North Pier
            - 6 PM
```

- Use `hermetic_search_urls` for canned search results and `web_fixture_url` /
  `web_fixture_html` for the page body. For attachments, use `inputs.document`
  with `filename`, `kind`, and `text`. Put the upload caption in `inputs.prompt`
  and keep the answer in the file fixture.
- Use an existing evaluator to assert the tool, persisted state, or reply that
  distinguishes the fix from the bug.
- In the old engine's `--mock` mode, `mock_reply` supplies model output and
  `mock_call_tools` controls model-issued calls. Use `[]` for a deterministic
  route or a reply-only turn. Omit either field to keep the default for that
  field. When the regression concerns dispatch or extraction, assert that behavior
  at the relevant boundary before supplying any canned answer.

## Pending regressions

`evals/regression-pending.yaml` is a standalone dataset outside the CI eval
gate. It holds cases whose fixes or nb harness support are pending, or that must
land before the destination suite's baseline can be updated. Keep the desired
behavior in the assertions and record the reason for pending status in the PR.

HEA-209's query expansion is already on this checkout. The hermetic nb test
checks the query received by the search backend because the shared eval search
fixture returns the same URLs for any query. When updating the baseline, move
the case to `evals/reliability-web-search.yaml` and update the test's dataset path.
Keep that test after the move: the case's graders cannot tell an expanded query
from an unexpanded one.

The HEA-210 nb tests run both uploads with `HEARTH_NB_DOCUMENT_QA_ENABLED=1`
and check the default-off stub separately. They replace the model call, so they
cover ingest, extraction, and reply composition, not model answers.

Once the nb eval runner can exercise inbound attachments, verify both document
cases with nb and move them to `evals/reliability-telegram-documents.yaml`.
Point the hermetic nb tests at that suite and update the destination suite's
baseline per the [regression eval policy](REGRESSION-EVAL-POLICY.md).
