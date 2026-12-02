# 独立会话服务

会话服务可以与 CRM 同机部署，也可以安装到另一台 Linux 服务器。它使用独立的 PostgreSQL 数据库和媒体存储。服务内的工作区入口是 `/app/`，登录页是 `/login/`，就绪检查是 `/health/ready`，接口描述位于 `/api/v1/openapi.json`。CRM 通过[签名连接器](../../deploy/plugins/README.md)授权访问工作区。

## 发布者构建

目标为 Linux amd64、CPython 3.12。按 `requirements-source.txt` 的版本和哈希准备离线 wheel。下列入口都从仓库根目录运行；每个工具的 `--help` 列出具体路径参数。

1. `python tools/verify_conversation_wheels.py` 校验 wheel 并输出来源记录。
2. `python tools/build_conversation_distribution.py` 使用批准的 Python 和 PostgreSQL 镜像摘要、离线 wheel 和发布者签名文件构建发行包。
3. `python tools/build_conversation_image.py` 从已验签发行包构建运行镜像并生成构建记录。随后用 `python tools/export_conversation_runtime.py` 导出运行镜像、描述和签名。
4. `python tools/build_conversation_bootstrap.py` 使用经上一步来源核验的 packaging wheel 构建独立入口。发布时提供入口签名，通过独立渠道交付发布者公钥。部署方保管签名私钥。

## 安装与访问

部署主机需要 Docker、systemd、OpenSSL 3、Python 3.12 与 venv。先在系统端使用同一发布者的 DER 公钥校验引导程序。下面示例在发行物所在目录执行，路径由部署管理员指定。

```sh
openssl pkeyutl -verify -rawin -pubin -keyform DER \
  -inkey /trusted/publisher.der -in conversations-bootstrap.pyz \
  -sigfile conversations-bootstrap.pyz.sig
```

验签通过后执行安装入口，传入同一发布者的原始 32 字节公钥，以及已批准的数据盘路径。

```sh
python3 conversations-bootstrap.pyz --action install \
  --publisher-key /trusted/publisher.pub --bundle conversations.zip \
  --runtime-document runtime.json --runtime-signature runtime.sig \
  --runtime-archive runtime.tar --work-root /var/lib/conversations-bootstrap \
  --install-root /opt/conversations-control --instance-id conversations-main \
  --storage-root data=/srv/conversations-data --installer-port 19020 \
  --service-port 19022
```

本机通过回环地址进入安装控制台。异机部署时，将业务端口经 HTTPS 反向代理发布，用 `--public-url` 指定对外地址，安装控制台保留在受保护的管理网络。完成控制台首次设置后，在 CRM 的站点连接配置中登记该地址，完成 OAuth 授权并打开会话工作区。WhatsApp 接收与发送另需在服务内配置对应号码及渠道凭据。
