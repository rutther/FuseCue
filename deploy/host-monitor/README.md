# Linux 主机监控

系统管理员从「系统 → 运维监控」查看 CPU、内存、磁盘容量、磁盘和网络吞吐，或调整采样间隔与保留时间。采集器运行在宿主机，通过本地 SQLite 文件向 CRM 提供数据。支持可通过 UUID 识别的 Linux 块设备文件系统；数据盘可选。网站数据库继续使用 PostgreSQL。

在发布源码根目录，以系统管理员身份安装到全新目录。以下命令按默认 CRM 用户 UID 10001 配置权限。自定义运行用户时需替换该值。

```sh
useradd --system --no-create-home --shell /usr/sbin/nologin vorntek-monitor
install -d /usr/local/lib/vorntek-monitor /etc/vorntek
install -m 0644 deploy/host-monitor/sampler.py apps/crm/console/host_monitor_store.py /usr/local/lib/vorntek-monitor/
install -d -m 0755 -o vorntek-monitor /var/lib/siteos-host-monitor
install -d -m 0755 -o vorntek-monitor /var/lib/siteos-host-monitor/settings
findmnt -no TARGET,UUID /
```

将上一步显示的实际 UUID 写入 `/etc/vorntek/host-monitor.env` 的 `ROOT_UUID`。有独立数据盘时，用 `findmnt -no TARGET,UUID --mountpoint /实际挂载点` 核对，再将 `EXTRA_MONITOR_ARGS` 设为 `"--data-mount /实际挂载点 --data-uuid 实际UUID"`。只有系统盘时写 `EXTRA_MONITOR_ARGS=""`。UUID 与实际挂载不符时采集器拒绝启动。

```sh
sudo -u vorntek-monitor python3 -B /usr/local/lib/vorntek-monitor/sampler.py --initialize --state /var/lib/siteos-host-monitor --root-uuid "$(findmnt -no UUID /)"
chown 10001 /var/lib/siteos-host-monitor/settings /var/lib/siteos-host-monitor/settings/policy.db
chmod 0644 /var/lib/siteos-host-monitor/settings/policy.db /var/lib/siteos-host-monitor/samples.db
install -m 0644 deploy/host-monitor/vorntek-host-monitor.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now vorntek-host-monitor
docker compose -f compose.yaml -f deploy/host-monitor/compose.yaml up -d crm
```

打开后台 `/admin/system/monitor/`，等两个采样周期，再与宿主机 `df -h` 对照。页面的数据库备份与巡检信息来自额外的宿主机回执，未接入时该区域显示等待状态。后续运行 Compose 命令时继续使用同一组配置文件。
