# 贡献指南

欢迎提交缺陷报告、文档修正和功能改进。问题报告请提供最短复现步骤、预期结果、实际结果，以及使用的分支或提交。[GitHub Issues](https://github.com/shunwang-crypto/suwen-ai/issues)

## 开始开发

按 [快速开始](README.md#快速开始)安装依赖并启动服务。示例配置提供开发模型响应，适合调试接口和工作流。真实模型或课程评测的配置见[开发与评测](docs/development.md#模型模式)。

日常贡献从 `main` 创建按改动命名的分支。例如，改进检索评测时，可以使用 `retrieval-evaluation`。继续现有功能开发时，以对应工作分支为基准。已合入的改动可以通过 Pull Request 和提交历史查看。

## 验证改动

| 改动范围 | 验证方式 |
| --- | --- |
| 文档 | `make docs-check` |
| Python | `make lint` 和对应的 `make test-unit` |
| API、数据库或异步任务 | 对应的 `make test-integration`，表结构变更补跑迁移测试 |
| Web | `make test-web` |
| Agent 或检索效果 | 固定模型、题集和语料运行对照评测，保留逐题结果 |

执行 `make` 前，将 `PY_ENV` 指向已激活的 Python 3.12 环境。后端测试可以用 `TEST` 指定测试文件或用例。[验证命令](docs/development.md#验证命令)

## 提交 Pull Request

在描述中说明用户遇到的问题、改动后的行为和验证命令。提交评测结果时，附上样本量、配置和失败案例。接口或数据模型变化请同步更新对应文档。[API 契约](docs/api-contract.md) · [数据模型](docs/data-model.md)
