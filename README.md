# localjudge

一个极简的本地评测工具，支持 [tuack](https://gitee.com/mulab/oi_tools) 格式的题目。可以直接从题目目录读取内容，在浏览器里看题面、交代码和打模拟赛。

## 使用方法

将源代码下载到本地后在仓库根目录运行：

```sh
pip install -r requirements.txt
```

来安装依赖。安装完成后运行如下命令启动服务端：

```sh
./lj                 # Windows: python lj
```

启动后会自动打开 `http://127.0.0.1:2357/`。可用参数：`-p PORT`（指定端口）、`-n`（不自动打开浏览器）。在首页点击“添加题目”，选择一个或多个目录（如 `examples`）即可添加其中的题目。

环境要求：Python ≥ 3.9 和 `g++`（可用 `CXX=...` 覆盖）。带 checker 的题目需要把 `testlib.h` 放到 `var/testlib.h`；缺少时 `lj` 会在启动时提示并打印下载地址。题面中的数学公式通过 CDN 加载 KaTeX 渲染，离线时直接显示 TeX 源码。

## 功能

### 题目

添加目录时，会扫描该目录及其子目录，将 `conf.yaml` 中标记为 `folder: problem` 的目录注册为题目。

题目内容直接从原目录读取，修改后会立即生效。

题面和 `solution/` 按 tuack 模板渲染，`down/` 中的文件提供下载。

### 评测

支持 C++ 和 Python。测试数据为 `data/*.in` 和 `*.ans`（有 checker 时 `.ans` 可省略），按 `subtasks[].regex` 分组；每个子任务取所有测试点中的最低分，比赛中每个子任务取历次提交的最高分（类似 CMS）。未配置 `subtasks` 时，所有测试点平分 100 分。
- 程序既可使用 `<name>.in` / `<name>.out` 文件读写，也可使用标准输入输出。
- 存在 `data/<name>_grader.cpp` 时，会与 C++ 提交一起编译（函数接口题）。
- 存在 `data/<name>_checker.cpp`（testlib）时，作为 Special Judge 使用，支持部分分。
- 在 `users` 中登记的程序可一键评测，并与 `expected` 预期分数对比。

题目类型由 `conf.yaml` 的 `type` 决定：`program`（默认，即上述传统题）或 `communication`（通信题）；其他类型不支持，评测会直接以 JE 结束。

通信题按 [CMS 的 Communication](https://cms.readthedocs.io/en/latest/Task%20types.html#communication) 方式评测：

- `data/manager.cpp` 为 manager，单独编译；它从标准输入读测试点的 `.in`，向标准输出写 `[0, 1]` 内的得分，向标准错误写提示信息。不需要 `.ans` 和 checker。
- 存在 `data/stub.cpp` 时，会与 C++ 提交一起编译；此时不支持 Python。
- 选手程序同时运行 `num processes` 份（默认 2），每份通过一对 FIFO（Windows 下为命名管道）与 manager 通信。manager 的参数依次为每个进程的两个 FIFO（选手到 manager、manager 到选手）；选手程序的参数为它的两个 FIFO（manager 到选手、选手到 manager），进程数大于 1 时再加上进程编号（从 0 开始）。
- `user io: std_io` 时，FIFO 改为接到选手程序的标准输入输出，不再作为参数传入。
- 时间取所有进程之和，内存取各进程的最大值。

### 比赛

`conf.yaml` 中包含 `folder: contest`（或 `day`）、`subdir` 及可选的 `duration`（时长，单位为分钟）的目录，会连同其中的题目一起作为比赛添加（有改动时重新添加即可更新）；也可以在首页新建比赛。

支持 IOI 风格的虚拟参赛（实时反馈，各子任务取最高分）。

同一时间只能进行一场比赛，比赛期间对应题目的题解会被隐藏。

## 说明

- localjudge 写入的所有数据都在同目录的 `var/` 下（SQLite 数据库位于 `var/localjudge.db`），删除 `var/` 即可重置。不会改动题目目录，提交代码在临时目录中运行。
- 没有沙箱隔离：提交的代码以当前用户权限运行，仅测量时间和内存限制，不做进程隔离。服务仅监听 `127.0.0.1`，并拒绝跨站请求。
