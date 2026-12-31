# Licensing

OpenInvest is source-available under **MITNC-1.0** (MIT + NO CLAUDE; see [LICENSE](LICENSE)) for project-owner material that may be licensed under those terms. MITNC-1.0 is not an OSI-approved open-source license.

Previously released versions and existing grants under [MIT](#retained-mit-license) remain valid. No rights previously granted under MIT are revoked. Third-party contributions and material are not relicensed by this change: they retain their original terms and notices. In files with mixed or uncertain ownership, retain the existing MIT terms unless and until permission for a change is obtained. This protection also applies to contributions that moved or are not listed below.

The separately distributed agent plugin in `plugin/` retains MIT as declared in its existing manifests; see [plugin/LICENSE](plugin/LICENSE). Any independent marketplace grants already made remain in effect. This document does not change the terms of upstream dependencies or separately licensed assets.

## Files retained under MIT

The following current paths have known external or uncertain contribution history and retain their existing MIT terms; this list is not a limitation on the third-party protection above.

- `.env.example`
- `.github/workflows/ci.yml`
- `README.md`
- `README_zh.md`
- `docs/assets/logo-400.png`
- `docs/logo.svg`
- `experiments/cooldown-demo/data/stickers/cheer.jpg`
- `experiments/cooldown-demo/data/stickers/hero.jpg`
- `experiments/cooldown-demo/data/stickers/lose.gif`
- `experiments/cooldown-demo/data/stickers/tie.jpg`
- `experiments/cooldown-demo/data/stickers/win.jpg`
- `src/openinvest/calc/strategy_metrics.py`
- `src/openinvest/capabilities/committee/cio/cio.py`
- `src/openinvest/capabilities/committee/i18n.py`
- `src/openinvest/capabilities/committee/macro_strategist/__init__.py`
- `src/openinvest/capabilities/committee/macro_strategist/macro_strategist.py`
- `src/openinvest/capabilities/committee/quant/quant.py`
- `src/openinvest/capabilities/committee/risk_officer/risk_officer.py`
- `src/openinvest/cli.py`
- `src/openinvest/connectors/mcp_server.py`
- `src/openinvest/connectors/web_api/models.py`
- `src/openinvest/connectors/web_api/routers/regime.py`
- `src/openinvest/connectors/web_api/routers/strategy_write.py`
- `src/openinvest/core/committee/views.py`
- `src/openinvest/core/config/__init__.py`
- `src/openinvest/core/config/_loader.py`
- `src/openinvest/core/config/tunable.py`
- `src/openinvest/core/runner/coordinator.py`
- `src/openinvest/core/runner/session.py`
- `src/openinvest/core/schemas.py`
- `src/openinvest/remote_dispatch.py`
- `src/openinvest/services/holdings_import.py`
- `src/openinvest/services/news_sources/rss_feed.py`
- `src/openinvest/services/skill_views.py`
- `src/openinvest/services/strategy_write.py`
- `src/openinvest/services/symbol_map.py`
- `src/openinvest/skill_cmds/committee_cmds.py`
- `src/openinvest/skill_cmds/strategy_cmds.py`
- `src/openinvest/utils/README.md`
- `src/openinvest/utils/advisory.py`
- `src/openinvest/utils/eastmoney_fund.py`
- `src/openinvest/utils/quotes.py`
- `src/openinvest/utils/sentiment.py`
- `src/openinvest/utils/valuation.py`
- `tests/test_committee_cmds_i18n.py`
- `tests/test_committee_contract.py`
- `tests/test_committee_parser.py`
- `tests/test_config.py`
- `tests/test_consolidation_lock.py`
- `tests/test_eastmoney_fund.py`
- `tests/test_holdings_import.py`
- `tests/test_mcp_http.py`
- `tests/test_mcp_http_integration.py`
- `tests/test_mcp_server.py`
- `tests/test_news_feeds.py`
- `tests/test_paper_trade_simulator.py`
- `tests/test_quotes.py`
- `tests/test_schemas.py`
- `tests/test_status_generic_holdings.py`
- `tests/test_strategy_write_service.py`
- `tests/test_symbol_map.py`
- `tests/test_web_api.py`

License text: [MITNC-1.0 upstream](https://github.com/the-shop/mitnc/blob/main/LICENSE); retained MIT text: [Retained MIT license](#retained-mit-license).

## Retained MIT license

```text
MIT License

Copyright (c) 2026 longsizhuo

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
