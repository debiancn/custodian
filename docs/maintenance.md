# 维护任务

`custodian`管理下载、待导入任务和发布。配置示例见`examples/maintenance.toml`。下载文件、任务数据库和锁保存在配置的`state_dir`；aptly继续管理仓库和包池。

## 配置

正式配置路径为`/etc/custodian/maintenance.toml`，也可以通过`--config`指定本地配置。先根据实际仓库和公钥路径调整示例，再进行预演。APT来源必须提供已信任的keyring，验证InRelease签名和索引SHA256；直链来源检查HTTPS、包身份、完整解压，以及配置中可选的`sha256`和`size`。

普通APT来源按`dists/<distribution>/<component>/binary-<arch>/Packages`查找索引。若上游是 flat 仓库（apt 源写成`deb <url> ./`，`InRelease`/`Release`和`Packages`位于仓库根目录，例如 NextTrace、Typora），在`[[sources]]`中设置`flat = true`（或写`distribution = "./"`）；此时忽略`components`，直接从根目录读取`Packages`。

`targets`为已存在且以同名distribution发布到本地根前缀的aptly仓库。`check_interval`单位为秒；`keep_versions`是每个目标仓库内、每个包名/架构保留的最新版本数量；按Debian版本语义计数，等价版本一起保留。`packages`之外的包不会加入版本淘汰清单。

## 预演和状态

```sh
custodian --config maintenance.toml plan
custodian --config maintenance.toml plan --check-upstream
custodian --config maintenance.toml status
custodian --config maintenance.toml cleanup --dry-run
```

`plan`读取当前aptly库存，列出按Debian版本顺序计算的旧版本候选；`--check-upstream`额外读取并验证上游索引，不下载deb。`cleanup --dry-run`同时显示aptly全库无引用文件的预演输出。预演不移除仓库引用或包文件，同时列出可回收的任务缓存。

## 下载、导入和发布

```sh
custodian --config maintenance.toml fetch
custodian --config maintenance.toml run
custodian --config maintenance.toml run --no-fetch
custodian --config maintenance.toml run --cleanup
custodian --config maintenance.toml publish
```

`fetch`只下载和排队，不修改aptly仓库。`run`先重试待发布任务，再检查到期来源、导入、发布并更新搜索JSON。`--force-check`忽略来源检查间隔。`--cleanup`在本轮全部成功后执行旧版本清理。`publish`只重试已有的待发布记录。

一次下载可用于多个目标仓库。APT来源的版本和SHA256已在所有目标中存在时跳过下载；直链来源没有版本索引时，需要下载后识别包身份。验证后的包保存在按SHA256区分的目录中，以标准包名导入。相同内容跳过，跨仓库复用已有记录；同版本同架构内容不同会保留为冲突，不自动force-replace。

任务进度写入SQLite。修改仓库前先登记待发布状态，失败后下一次执行继续；任务已经完成但包后来被移出仓库时，会重新打开对应目标。每个候选独立处理，一个包冲突不会阻断同来源的其他包。

## 健康检查

```sh
custodian --config maintenance.toml health
custodian --config maintenance.toml health --public-url https://repo.debiancn.org/
```

`health`只读任务数据库和已发布文件，不调用aptly、不下载上游包、不导入或修改仓库。输出JSON，健康时退出0，异常或检查未完成时退出1，参数错误退出2。结果包括`healthy`、`complete`、`checked_at`、各项`checks`和`errors`。

检查项包括最近一次完整`run`的成功时间及最后错误、待处理目标数量与年龄、任务冲突、发布失败、来源检查时间、状态目录与发布目录的可用空间，以及Release校验和、Packages/Sources、搜索JSON和包文件的存在性与大小。包文件内容不逐一重新计算哈希。Release仅提供压缩版Contents时，解压后核对其逻辑索引校验和。

只运行`upload`、`fetch`、`publish`或`run --no-fetch`不会更新完整维护成功时间。没有下载到新版本但完整`run`成功，仍会更新该时间。升级旧数据库后，要先完成一次完整`run`才有这条记录；`health`本身不会升级数据库或用文件修改时间推断成功。失败重试保留原待处理起始时间。

`[health]`配置见示例。默认完整运行允许间隔3600秒，待处理目标允许100个、最长3600秒；冲突和已记录的错误立即报告。来源检查按各自`check_interval`加3600秒宽限判断。可用空间须同时满足至少1GiB和10%。这些阈值分别由`max_run_age`、`max_pending_tasks`、`max_pending_age`、`min_free_bytes`、`min_free_percent`调整。

设置`public_url`或传入`--public-url`后，还通过HTTP核对Release/InRelease、各Packages/Sources表示和搜索JSON是否与本地一致；HTTP检查使用`http_timeout`（默认10秒）限制请求等待。HTTPS用于公网，HTTP仅允许loopback测试地址。未配置URL时，`checks.http.status`为`skipped`，其余检查照常执行。

维护或元数据进程持锁时，索引检查返回`deferred`，`complete`和`healthy`均为false，退出1；可稍后重试。此时不会等待长任务结束，也不会打开aptly数据库。

## 人工上传

直接上传并立即发布，无需为单次上传编写TOML：

```sh
custodian upload --repo trixie package.deb
custodian upload --repo bookworm --repo trixie package.dsc
custodian upload --repo trixie first.deb second.deb
```

`upload`先校验全部输入，再导入指定仓库、发布并更新搜索JSON。它只处理本次提交的文件和目标仓库；重复内容跳过导入，同包名/版本/架构的内容冲突会报错。命令完成后输出JSON结果；校验、导入或发布失败时返回非零状态，已登记的任务和待发布记录可继续重试。

目标仓库必须已存在，并以同名distribution发布到本地根前缀。已有`/etc/custodian/maintenance.toml`时，沿用其中的公共路径配置，不读取下载来源；也可通过全局`--config`指定公共配置。没有TOML时，默认使用`/etc/aptly.conf`和`/srv/repo/custodian`，发布目录由aptly的`rootDir`推导。可在`upload`后用`--aptly-config`、`--aptly-binary`、`--state-dir`、`--publish-root`覆盖路径，例如：

```sh
custodian upload --aptly-config /path/to/aptly.conf \
  --state-dir /path/to/custodian-state --repo trixie package.deb
```

命令应以管理该aptly仓库的用户运行。校验deb时通过管道逐项读取解压后的内容，不写入临时目录，因此大包不受`/tmp`容量限制。源包的`.dsc`和其引用文件必须位于同一目录。上传时验证全部文件的大小和SHA256，并复制为独立的完整任务。源包指纹包含`.dsc`和所有关联文件，原输入保留。

需要稍后统一导入时，仍可使用`enqueue`：

```sh
custodian --config maintenance.toml enqueue --repo trixie package.deb
custodian --config maintenance.toml enqueue --repo bookworm --repo trixie package.dsc
custodian --config maintenance.toml run --no-fetch
```

`status`显示冲突和失败记录。确认冲突原因并处理仓库或输入后，可再次执行`upload`重新检查，或用`custodian --config maintenance.toml retry JOB_ID`重新开放队列中的冲突任务。这些命令不强制替换包。来源索引中的冲突修复后，可用`run --force-check`立即重新检查。

## 清理旧版本

```sh
custodian --config maintenance.toml cleanup --dry-run
custodian --config maintenance.toml cleanup
```

实际清理只移除配置中列出的包超出`keep_versions`的旧版本引用。它先恢复待发布任务，再重新计算保留列表，移除旧版本、发布并核对Packages/Sources与仓库库存一致，更新搜索JSON，最后执行aptly的`db cleanup`。这个回收步骤覆盖整个aptly数据库的无引用文件；其他仓库和snapshot仍引用的包继续保留。

发布或校验失败时保留待发布记录，停止回收；再次运行`cleanup`即可继续。实际清理还回收custodian缓存中已完成、所有仓库均不再引用的包文件。待处理或冲突任务使用的缓存保留，任务历史和原始上传文件保留。

## 定时器

提供`custodian-maintenance.service`和13分钟timer，配置不存在时不运行。安装包不会自动启用它们。timer执行`run --cleanup`。每次任务共用一把锁，防止手工命令和定时任务同时修改仓库。成功发布后会立即生成搜索JSON，原有的元数据定时器可继续运行。

切换生产前，先停止对应的旧下载和导入cron，确认目标、公钥、签名和目录权限，再启用新timer。部署步骤应先预演，再执行首次维护，最后启用timer。

## 下载量统计

```sh
custodian --config maintenance.toml download-stats
custodian download-stats --log '/var/log/nginx/access.log*'
```

`download-stats`读取nginx访问日志并汇总软件包下载量，`--log`可重复指定路径或glob，默认使用`CUSTODIAN_NGINX_LOG`，否则为`/var/log/nginx/access.log*`（同时包含轮转和gzip压缩日志）。它不调用aptly，也不修改仓库内容；输出写入发布目录的`info/downloads.json`。

只统计 User-Agent 含`APT-HTTP/`的 APT 客户端发出的、`GET /pool/`下`.deb`文件且状态码为200或206的请求；索引、HEAD请求、其他文件、浏览器、爬虫和 wget/curl 等非 APT 流量不计入`downloads.json`（SQLite 内部仍保留分类计数以便排查）。`requests`是成功请求数（含206续传），`downloads`是完成的下载数，`bytes`是传输的响应体字节数。索引提供`Size`时，只有200且响应字节数达到文件大小的请求才算完整下载；大小未知时按200计；206 Range请求不计为完整下载。这只是 APT 下载口径：`apt download`等只下载不安装的操作也会计入，HTTP 日志无法确认安装是否完成。包名、版本和架构取自已发布的`info/*.json`；已经不在索引中的旧文件会根据pool文件名做尽力而为的映射并保留。

统计库保存在状态目录的`downloads.sqlite3`，按日志轮转周期和自然日记录。重新读取同一周期会替换该周期的贡献，因此重复运行不会重复计数；日志轮转删除后，已经汇总的周期仍保留。不保存原始客户端IP。当前自然日以及最早保留的那一天可能只有部分数据；长期统计依靠已持久化的周期，而不是保留期的日志。源站日志不包含USTC、XTOM等下游镜像站点的下载。

nginx日志通常属于`www-data:adm`且权限为`0640`。需要以有读取权限的账户运行；打包的`custodian-download-stats.service`使用`repo`用户并附加`adm`组。service和timer默认不启用，部署时检查配置后手动启用：

```sh
sudo systemctl enable --now custodian-download-stats.timer
```

## 本地验证

```sh
uv sync --locked
uv run pytest
```

真实aptly端到端测试使用临时仓库和临时GPG密钥。系统未安装aptly时，可通过`CUSTODIAN_TEST_APTLY=/absolute/path/to/aptly`指定独立测试二进制。全部测试与服务器生产仓库分离。
