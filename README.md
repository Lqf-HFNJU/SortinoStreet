<h1 align="center">SortinoStreet</h1>

<p align="center">
  <strong>Evaluating Persistent LLM Traders Against the Tape</strong>
</p>



<div align="center">

[![Project Page](https://img.shields.io/badge/Project%20Page-0f172a)](https://lqf-hfnju.github.io/SortinoStreet/)
[![Paper](https://img.shields.io/badge/arXiv-2612.36412-b31b1b.svg)](https://arxiv.org/pdf/2612.36412)
[![Installation](https://img.shields.io/badge/Installation-2563eb)](#installation)
[![Quick Start](https://img.shields.io/badge/Quick%20Start-1666a3)](docs/QUICKSTART.md)
[![Data Guide](https://img.shields.io/badge/Data%20Guide-008571)](docs/DATA.md)
[![Citation](https://img.shields.io/badge/Cite-BibTeX-955139)](#citation)

</div>

**SortinoStreet** evaluates how language models manage a portfolio of US stocks, ETFs and options across trading days. Agents use a common interface to research markets and place orders in an Alpaca paper account or a local backtest. Orders can fill between decisions, so agents must adjust their plans as cash and positions change.

[**DayWeave**](docs/ARCHITECTURE.md) gives each agent a daily routine. The agent plans before the market opens, trades during the session and reviews its decisions after the close. It decides which notes and lessons to carry into the next conversation.

![SortinoStreet connects agents to market research, account management and order execution in paper trading and historical backtests.](docs/figures/environment_overview.png)


## Installation

Use Python 3.11+ on Linux or macOS. Run these commands from the repository root.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[data,web]'
test -e .env || cp .env.example .env
```

Set `LLM_API_KEY` for your model in `.env`. See the [environment template](.env.example) for provider keys. Exported variables take precedence.

## Quick Start

| Experiment | Start here |
| --- | --- |
| Paper trading | [Connect an Alpaca paper account](docs/QUICKSTART.md#paper-trading) to trade with simulated funds in real time. |
| Small backtest | [Prepare one week of data for QCOM and QQQ](docs/DATA.md), then [run three sessions](docs/QUICKSTART.md#small-backtest) without Docker. |
| Research backtests | [Prepare the data](docs/DATA.md) for March–August or September–October, then [run the matching configuration](docs/QUICKSTART.md#research-backtests). |

## Citation

```bibtex
@misc{lu2026sortinostreetevaluatingpersistentllm,
      title={SortinoStreet: Evaluating Persistent LLM Traders Against the Tape},
      author={Quanfeng Lu and Yike Wang and Shuai Zhong and Jiayan Guo and Sijun He and Ye Luo and Ping Luo},
      year={2026},
      eprint={2612.36412},
      archivePrefix={arXiv},
      primaryClass={cs.CL},
      url={https://arxiv.org/abs/2612.36412},
}
```

## License and acknowledgments

The code and documentation are available under the [MIT License](LICENSE). Market data and news are subject to each provider's terms. The figures use model icons from [LobeHub Icons](https://github.com/lobehub/lobe-icons) under its [MIT License](docs/figures/LICENSE.lobe-icons). Brand names and logos belong to their respective owners.
