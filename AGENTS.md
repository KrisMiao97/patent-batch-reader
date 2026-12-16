# 仓库导航

- [README.md](README.md) 介绍公开版用途、安装步骤和发行入口。
- [patent-batch-reader/SKILL.md](patent-batch-reader/SKILL.md) 是使用说明和任务入口。
- [脚本](patent-batch-reader/scripts/)、[测试](patent-batch-reader/tests/)和[教学样例](patent-batch-reader/examples/)随公开版分发。

装好 [CI 所列的测试依赖](.github/workflows/ci.yml) 后，在仓库根目录离线运行快测。若 Node.js 找不到 Marked，设置 `PATENT_READER_MARKED_MODULE` 指向已安装的包目录。macOS 上用物理路径设置临时目录。

```sh
TMPDIR="$(cd "${TMPDIR:-/tmp}" && pwd -P)" python3 -B -m unittest discover -s patent-batch-reader/tests -p 'test_*.py' -v
```

维护侧发布前，按本机 `skill-gate` 登记配置核对维护源及候选的链接、体积预算和隐私规则。
本仓是公开发行仓。私有维护源 `patent-batch-reader` 里的改动须经脱敏检查后才能同步到公开版。
严禁提交真实客户案卷、内部路径或未脱敏样例。
