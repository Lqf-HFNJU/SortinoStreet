# Prepare backtest data

After [installation](../README.md#installation), run the commands from the repository root. Paper trading needs no historical dataset.

## Choose a dataset

| Download configuration | Evaluation sessions | Local dataset |
| --- | --- | --- |
| [config/download.example.yaml](../config/download.example.yaml) | December 16–18, 2026 (3) | `us_equity_example` |
| [config/download.march-august.yaml](../config/download.march-august.yaml) | March 2–August 31, 2026 (127) | `march-august` |
| [config/download.september-october.yaml](../config/download.september-october.yaml) | September 14–October 2, 2026 (15) | `september-october` |

The small example uses December 14–15 for warmup. It downloads minute bars, profiles, corporate actions and news for QCOM and QQQ. QCOM also has option chains, financial statements and earnings dates. The macro feed combines eight FRED series with QQQ as the Nasdaq-100 proxy.

Preview the dates, sources, request limits, required keys and coverage policy offline. Set `CONFIG` to the example or either research file.

```bash
CONFIG=config/download.example.yaml
sortinostreet-download --config "$CONFIG" --plan
```

## Set credentials

Set these credentials in `.env` for all three configurations.

| Source | Variables in `.env` |
| --- | --- |
| Massive market data and news | `MASSIVE_API_KEY` or `POLYGON_API_KEY` |
| Alpaca news and, for research datasets, BTC/USD bars | `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` |
| Finnhub company and ETF news | `FINNHUB_API_KEY` |
| SEC filings | `SEC_USER_AGENT` with your application name and contact email |
| FRED macroeconomic data | `FRED_API_KEY` |
| Alpha Vantage earnings dates | `ALPHA_VANTAGE_API_KEY` |

The small example classifies market-wide news locally with `rules`. **Both research datasets** use an OpenAI-compatible Chat Completions gateway. Set `NEWS_LLM_BASE_URL` to its API base URL (e.g. `https://gateway.example.org/v1`) and `NEWS_LLM_MODEL` to its exact model ID. The downloader appends `/chat/completions` and authenticates with `NEWS_LLM_API_KEY`. Configure all three values even if the trading agent uses the same gateway.

Research downloads send market-wide headlines and summaries from Massive and Alpaca to this model. These calls may incur charges. Labels are cached separately for each model and endpoint. Company feeds skip classification. Backtests reuse saved labels.

We use **Massive's free plan**. All three configurations cap Massive requests at 4.8 per minute, just below the [free plan's limit of 5 per minute](https://massive.com/knowledge-base/article/what-is-the-request-limit-for-massives-restful-apis). The downloader fetches minute bars separately for each standard option contract. At this rate, allow about three hours for the small example and days or weeks for the research datasets.

For faster downloads, upgrade your Massive subscription and raise `providers.massive.requests_per_minute` to match your plan. Increase `workers` if you need more concurrent requests. Check that your plan covers historical options data.

## Download and validate

Use the same shell and `CONFIG` value as above. Repeating the download command resumes verified work.

```bash
sortinostreet-download --config "$CONFIG"
sortinostreet-download --config "$CONFIG" --validate-only
```

Check for `status: complete` after downloading and both `passed: true` and `backtest_ready: true` after validation. For a partial build, inspect `failures` and `validation_errors`, resolve the cause and repeat the download. A Finnhub response with 250 or more articles for one symbol on one UTC day fails the build because the result may be truncated.

Each warmup and evaluation day requires at least 90% regular-session coverage for the symbols in `validation.require_regular_coverage`. This includes QCOM and QQQ in the small example and the ten underlying stocks, SPY, QQQ and DIA in the research datasets. Review `datasets/<name>/audit/market_coverage.json` for missing minutes. The 2 or 10 warmup sessions in these recipes trigger a warning for indicators requiring 200 sessions.

Keep `datasets/<name>/manifest.json` with your data. It records the download settings, file hashes and validation results.

### US equity trade dates

For stocks and ETFs, `start` and `end` are inclusive trade dates. From [December 7, 2026](https://massive.com/blog/us-equities-move-to-23-5-trading), each trade date runs from 21:00 ET the previous evening to 20:00 ET. Earlier dates follow the New York calendar day. Check `equity_bar_window` in `--plan` for the full range including warmup.

The downloader stores unadjusted UTC minute bars in `bars/<symbol>/1min.parquet` and preserves gaps. The coverage report counts `observed_overnight_minutes` separately. Backtests use the regular session calendar in `manifest.json`, including early closes.

### Financial statements and earnings announcements

Company statements use SEC filings available at each decision. The downloader derives quarterly operating cash flow from compatible cumulative amounts and leaves unsupported figures blank. Comparative EPS requires a verified share basis. Funds, including securities classified as `ETS`, retain their profiles and corporate actions and skip company filings and earnings.

Alpha Vantage supplies historical report dates. Future dates remain hidden until a reviewed announcement is available. To supply evidence, set `fundamentals.evidence_file` to a JSON file relative to the download YAML. Its `earnings` array takes one entry per symbol and report date with these fields.

| Fields | Values |
| --- | --- |
| `symbol`, `report_date`, `report_time` | Ticker, ISO date and one of `pre-market`, `post-market`, `intraday` or `unknown` |
| `schedule_announced_at` | Publication timestamp with UTC offset, or a date for visibility from the next midnight in New York |
| `source_url`, `document`, `sha256` | Public HTTPS announcement URL, local copy relative to the JSON file and its SHA-256 digest |

Next, [choose your model and run the matching backtest](QUICKSTART.md).
