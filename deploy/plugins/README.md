# 插件安装与维护

部署管理员维护可信发布者公钥。系统管理员在「系统 → 插件管理」安装经过签名的插件，再为指定站点启用。一个数据库对应一个插件安装执行器。站点可以单独停用插件。

## 启动宿主和安装执行器

先按仓库根目录的安装说明准备 Compose 环境和数据库密码文件。从仓库根目录运行以下命令。启动后，访问后台的 `/admin/system/plugins/`。

```sh
docker compose -f compose.yaml -f deploy/plugins/compose.yaml up --build -d
docker compose -f compose.yaml -f deploy/plugins/compose.yaml ps
```

CRM 的监督进程负责启动和切换 Gunicorn，安装进程通过内部 Unix 套接字交接。已安装包、运行版本和上传记录所在的文件存储随 `crm_runtime` 卷持久化。备份和恢复要配对保存该卷、数据库、部署密钥和发布者公钥清单。

## 准备可安装的包

在单独的构建环境安装 `apps/crm/requirements.lock`。下例使用部署方自己的 Ed25519 签名密钥，指向仓库以外的 PEM 文件。独立会话服务使用 `siteos-conversations-connector` 连接器。

```sh
python tools/build_plugin.py plugins/siteos-conversations-connector \
  --signing-key /secure/signing/connector.pem --key-id local-connector \
  --output /tmp/conversations-connector.ncpkg
```

将发布者公钥清单放在服务器上，并通过 `VORNTEK_PLUGIN_PUBLISHERS` 指向其绝对路径。默认清单为空。每个发布者条目包含 `public_key`（原始 32 字节公钥的 Base64 编码）、`revoked` 和允许签发的 `allowed_plugin_ids`；连接器的 ID 为 `siteos.conversations.connector`。外层格式见同目录的 `publishers.json`，条目放在 `publishers` 对象内，以 `--key-id` 的值作键。清单以只读方式挂载。替换公钥清单后，用相同两份 Compose 文件重新创建服务。

进入插件管理，上传包，核对版本后安装，查看操作记录，选择目标站点启用。升级用相同插件 ID 的新版签名包。独立会话服务需要另外安装，并在连接器中登记服务地址与授权。运行状态、已启用站点和服务连通性分别核验。

服务端的运行要求、安装包和访问入口见[独立会话服务](../../services/conversations/README.md)。

## 线索邮件

若要把某站点的新提醒交给规则工作区，运行 `python manage.py enable_lead_rule_mail --site YOUR_SITE_CODE`。命令会检查上一套投递任务，并创建两条初始关闭的规则。进入「系统 → 邮件投递」配置收件人和规则，再按部署策略启用 SMTP 与调度。重复执行命令不会覆盖已有配置。
