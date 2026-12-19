from __future__ import annotations

from collections import Counter

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from leads.models import LeadEventOutbox, LeadSubmission
from leads.readiness import is_real_public_id
from leads.services import integration_delivery_mode
from marketing.models import MarketingIntegration


DELIVERY_MODE_LABELS = {
    'live': 'live（正式发送）',
    'test': 'test（带测试事件码）',
    'validation': 'validation（仅验证，不正式发送）',
}


def _fmt_time(value) -> str:
    if not value:
        return ''
    if timezone.is_aware(value):
        value = timezone.localtime(value)
    return value.strftime('%m-%d %H:%M')


def _integration_snapshot(site) -> dict:
    integration = (
        MarketingIntegration.objects.select_related('provider')
        .filter(site=site, provider__code='meta', integration_type='pixel')
        .order_by('-enabled', '-id')
        .first()
    )
    if integration is None:
        return {
            'found': False,
            'enabled': False,
            'public_id': '',
            'has_secret': False,
            'delivery_mode': '',
            'api_version': '',
        }
    config = dict(integration.config_json or {})
    # Mirrors leads.services.resolve_meta_access_token: a reference field or the
    # inline access_token both make the delivery channel usable.
    has_credential = bool(str(integration.secret_ref or '').strip()) or bool(
        str(config.get('access_token') or '').strip()
    )
    return {
        'found': True,
        'enabled': bool(integration.enabled),
        'public_id': str(integration.public_id or '').strip(),
        'has_secret': has_credential,
        'delivery_mode': integration_delivery_mode(integration),
        'api_version': str(config.get('api_version') or '').strip(),
    }


def _outbox_snapshot(site) -> dict:
    queryset = LeadEventOutbox.objects.filter(submission__site=site)
    counts = Counter(str(value) for value in queryset.values_list('status', flat=True))
    return {
        'sent': counts.get('sent', 0),
        'failed': counts.get('failed', 0),
        'partial': counts.get('partial', 0),
        'pending': counts.get('pending', 0) + counts.get('waiting', 0),
        'total': sum(counts.values()),
        'last_sent_at': (
            queryset.filter(status='sent', dispatched_at__isnull=False)
            .order_by('-dispatched_at')
            .values_list('dispatched_at', flat=True)
            .first()
        ),
    }


def _lead_snapshot(site) -> dict:
    queryset = LeadSubmission.objects.filter(site=site)
    return {
        'total': queryset.count(),
        'contacted': queryset.filter(contacted_at__isnull=False).count(),
        'qualified': queryset.filter(qualified_at__isnull=False).count(),
        'won': queryset.filter(won_at__isnull=False).count(),
        'advanced': queryset.filter(
            Q(contacted_at__isnull=False)
            | Q(qualified_at__isnull=False)
            | Q(won_at__isnull=False)
        ).count(),
        'last_submitted_at': (
            queryset.order_by('-submitted_at').values_list('submitted_at', flat=True).first()
        ),
    }


def _summary_cards(integration: dict, outbox: dict, leads: dict) -> list[dict]:
    if not integration['found']:
        meta_card = {
            'value': '未配置',
            'description': '还没有 Meta 像素接入记录',
            'tone': 'danger',
        }
    elif not integration['enabled']:
        meta_card = {
            'value': '已停用',
            'description': '接入开关处于关闭状态',
            'tone': 'warning',
        }
    elif not is_real_public_id(integration['public_id']):
        meta_card = {
            'value': '待补数据集',
            'description': '公开 ID 仍是空值或占位值',
            'tone': 'warning',
        }
    else:
        meta_card = {
            'value': '已启用',
            'description': f'数据集 {integration["public_id"]}',
            'tone': 'success',
        }

    if outbox['total'] == 0:
        outbox_card = {'value': '0 条', 'description': '还没有回传事件', 'tone': 'secondary'}
    elif outbox['failed']:
        outbox_card = {
            'value': f'{outbox["sent"]} 条送达',
            'description': f'失败 {outbox["failed"]} 条，去事件运营处理',
            'tone': 'danger',
        }
    else:
        description = f'待发 {outbox["pending"]} 条' if outbox['pending'] else '队列健康'
        outbox_card = {'value': f'{outbox["sent"]} 条送达', 'description': description, 'tone': 'success'}

    if leads['total'] == 0:
        lead_card = {'value': '0', 'description': '还没有线索入库', 'tone': 'secondary'}
    else:
        lead_card = {
            'value': str(leads['total']),
            'description': f'最近提交 {_fmt_time(leads["last_submitted_at"])}',
            'tone': 'blue',
        }

    if leads['total'] == 0:
        advance_card = {'value': '—', 'description': '等有线索后开始', 'tone': 'secondary'}
    elif leads['advanced'] == 0:
        advance_card = {
            'value': '0',
            'description': f'{leads["total"]} 条线索都还没推进阶段',
            'tone': 'warning',
        }
    else:
        advance_card = {
            'value': str(leads['advanced']),
            'description': (
                f'已联系 {leads["contacted"]} · 合格 {leads["qualified"]} · 成交 {leads["won"]}'
            ),
            'tone': 'success',
        }

    return [
        {'label': 'Meta 接入', 'icon': 'radio-tower', **meta_card},
        {'label': '事件回传', 'icon': 'send', **outbox_card},
        {'label': '线索', 'icon': 'inbox', **lead_card},
        {'label': '跟进推进', 'icon': 'flag', **advance_card},
    ]


def _build_steps(*, integration: dict, outbox: dict, leads: dict, urls: dict) -> list[dict]:
    public_id = integration['public_id']

    if not integration['found']:
        step2_state = ('action', 'danger', 'circle-alert', '未找到 Meta 接入')
    elif not integration['enabled']:
        step2_state = ('watch', 'warning', 'clock-3', '接入已停用')
    elif not is_real_public_id(public_id):
        step2_state = ('action', 'danger', 'circle-alert', '数据集未配置')
    else:
        step2_state = ('done', 'success', 'circle-check-big', f'数据集 {public_id}')

    if not integration['found'] or not integration['enabled']:
        step3_state = ('action', 'warning', 'circle-alert', '等待接入启用')
    elif not integration['has_secret']:
        step3_state = ('action', 'danger', 'circle-alert', '缺少令牌引用')
    elif integration['delivery_mode'] != 'live':
        step3_state = ('watch', 'info', 'clock-3', '非正式发送模式')
    else:
        step3_state = ('done', 'success', 'circle-check-big', 'live 模式就绪')

    if outbox['sent'] > 0:
        step5_state = ('done', 'success', 'circle-check-big', f'已送达 {outbox["sent"]} 条')
    else:
        step5_state = ('watch', 'info', 'clock-3', '等待第一条回传')

    if leads['total'] > 0:
        step6_state = ('done', 'success', 'circle-check-big', f'已入库 {leads["total"]} 条')
    else:
        step6_state = ('watch', 'info', 'clock-3', '等待第一条线索')

    if leads['total'] == 0:
        step7_state = ('watch', 'info', 'clock-3', '等待线索')
    elif leads['advanced'] == 0:
        step7_state = ('action', 'warning', 'circle-alert', f'{leads["total"]} 条未跟进')
    else:
        step7_state = ('done', 'success', 'circle-check-big', f'已推进 {leads["advanced"]} 条')

    if outbox['failed'] > 0:
        step8_state = ('action', 'danger', 'circle-alert', f'{outbox["failed"]} 条失败待处理')
    elif outbox['sent'] > 0:
        step8_state = ('done', 'success', 'circle-check-big', '队列健康')
    else:
        step8_state = ('watch', 'info', 'clock-3', '暂无回传事件')

    def step(*, index, title, tag, state, meta_items, crm_items, verify, link=None):
        return {
            'index': index,
            'title': title,
            'tag_label': tag,
            'state': state[0],
            'state_tone': state[1],
            'state_icon': state[2],
            'state_label': state[3],
            'meta_items': meta_items,
            'crm_items': crm_items,
            'verify': verify,
            'link': link,
        }

    dataset_line = (
        f'CRM 的 Meta 接入已绑定数据集 {public_id}。'
        if is_real_public_id(public_id)
        else 'CRM 的 Meta 接入还没有绑定真实数据集编号。'
    )
    mode_line = (
        f'当前发送模式：{DELIVERY_MODE_LABELS.get(integration["delivery_mode"], "未配置")}；'
        f'API 版本 {integration["api_version"] or "未配置"}。'
    )
    sent_line = f'回传队列：已送达 {outbox["sent"]} 条、失败 {outbox["failed"]} 条。'
    last_sent_line = f'最近送达：{_fmt_time(outbox["last_sent_at"]) or "暂无"}。'
    lead_line = (
        f'当前线索：{leads["total"]} 条；最近提交 {_fmt_time(leads["last_submitted_at"]) or "暂无"}。'
    )
    stage_line = (
        f'当前：已联系 {leads["contacted"]} · 合格 {leads["qualified"]} · 成交 {leads["won"]}。'
    )
    queue_line = f'失败 {outbox["failed"]} 条、待发 {outbox["pending"]} 条；失败会自动重试。'

    return [
        step(
            index='01',
            title='账号地基：主页、广告账户与支付',
            tag='Meta 侧',
            state=('info', 'secondary', 'info', '按清单完成'),
            meta_items=[
                '创建或确认 Facebook 公共主页，广告以它为对外身份。',
                '在商务管理平台（BM）里把主页、广告账户、数据集收进同一个主体。',
                '开通广告账户并绑定支付方式；时区与货币一次设对，建完改不了。',
            ],
            crm_items=['这一步不涉及 CRM，完成后回到本页继续。'],
            verify='广告账户能正常创建广告、支付方式无报错。',
        ),
        step(
            index='02',
            title='数据源：数据集与像素',
            tag='两边联动',
            state=step2_state,
            meta_items=[
                '数据集（旧称像素）负责收集网站与 CRM 上报的事件。',
                '建议在商务管理平台完成网站域名验证，降低他人盗用风险。',
            ],
            crm_items=[
                dataset_line,
                '网站在表单页与产品页装载像素，未获同意不上报。',
            ],
            verify='事件管理工具里能看到网站来的 PageView 等事件。',
            link={'label': '查看平台接入', 'url': urls['platforms']},
        ),
        step(
            index='03',
            title='回传通道：服务器事件（CAPI）',
            tag='CRM 侧 · 自动',
            state=step3_state,
            meta_items=[
                '这一步不需要在 Meta 后台操作；确认通道就绪即可。',
            ],
            crm_items=[
                '表单提交即刻入队，由服务器直接上报 Meta（转化 API）。',
                '发送失败自动重试：约每 5 分钟一轮，长时间失败会退避。',
                mode_line,
            ],
            verify='事件运营页里出站事件状态为 sent；失败可精确重试。',
            link={'label': '打开事件运营', 'url': urls['events']},
        ),
        step(
            index='04',
            title='建广告：系列 → 广告组 → 广告',
            tag='Meta 侧',
            state=('info', 'secondary', 'list-checks', '按清单操作'),
            meta_items=[
                '广告系列：目标＝潜在客户；购买类型＝竞拍。',
                '广告组：转化发生位置＝网站；转化事件＝成为潜在客户（Lead）。',
                '广告组：先用小额日预算；受众＝目标国家＋语言、年龄放宽；版位用自动；竞价用最低成本；归因保持默认（点击 7 天＋浏览 1 天）。',
                '广告：身份＝公共主页；格式＝单视频；写好正文、标题、描述，按钮用「联系我们」或「获取报价」。',
                '目标网址＝网站首页（页面内就有询盘表单），网址参数：utm_source=facebook&utm_medium=cpc&utm_campaign={{campaign.name}}&utm_content={{ad.name}}。',
                '提交审核（通常几小时到 24 小时）；被驳回就按提示改素材或文案再交。',
            ],
            crm_items=['这一步不改 CRM；线索会按第 5、6 步自动落库。'],
            verify='广告状态变为「投放中」。',
        ),
        step(
            index='05',
            title='首单验证：事件与去重',
            tag='两边联动',
            state=step5_state,
            meta_items=[
                '打开事件管理工具查看 Lead 事件：浏览器与服务器各一条，同 event_id 去重后只算 1 次。',
                '演练用的测试事件码用完要清除，避免事件只进测试面板。',
            ],
            crm_items=[sent_line, last_sent_line],
            verify='真实提交一次表单，事件运营出现 sent 事件，Meta 侧计数 +1。',
            link={'label': '打开事件运营', 'url': urls['events']},
        ),
        step(
            index='06',
            title='客户旅程：从点击到入库',
            tag='网站与 CRM · 自动',
            state=step6_state,
            meta_items=[
                '客户点击广告 → 落地页记录点击编号（保留 90 天）→ 浏览行为自动上报。',
            ],
            crm_items=[
                lead_line,
                '同意门禁：未勾选营销同意时，标识符会被清空、不向 Meta 上报。',
            ],
            verify='线索列表里出现新提交（来源渠道 website）。',
        ),
        step(
            index='07',
            title='销售跟进：阶段推进与回传',
            tag='CRM 侧 · 人工',
            state=step7_state,
            meta_items=[
                '每推进一步都会自动回传：已联系 → contacted_lead；合格 → qualified_lead；成交 → converted（带成交金额）。',
            ],
            crm_items=[
                '在线索详情推进阶段：新 → 已联系 → 合格 → 成交。',
                '合格需要评分 ≥80 或人工覆盖；成交时填写金额，回报数据才完整。',
                stage_line,
            ],
            verify='推进一步后，事件运营出现对应事件（来源 crm）。',
            link={'label': '打开事件运营', 'url': urls['events']},
        ),
        step(
            index='08',
            title='优化与监控：让广告越跑越准',
            tag='循环',
            state=step8_state,
            meta_items=[
                '学习期：广告组约每周 50 个转化后才稳定，期间别大改预算和受众。',
                '进阶：把 qualified_lead / converted 注册成自定义转化，直接用「合格线索」做优化目标。',
            ],
            crm_items=[
                queue_line,
                '每周对账：Meta 报表的线索数 vs CRM 实际入库数。',
            ],
            verify='事件运营长期 0 失败；两边数字对得上。',
            link={'label': '打开事件运营', 'url': urls['events']},
        ),
    ]


def build_guided_loop_workspace(*, site) -> dict:
    urls = {
        'events': reverse('console:marketing_events'),
        'platforms': f'{reverse("console:marketing")}?tab=integrations',
    }
    integration = _integration_snapshot(site)
    outbox = _outbox_snapshot(site)
    leads = _lead_snapshot(site)
    steps = _build_steps(integration=integration, outbox=outbox, leads=leads, urls=urls)
    done_count = sum(1 for item in steps if item['state'] == 'done')

    return {
        'site': site,
        'title': '引导式闭环',
        'description': '按平台与获客路径分步搭建：左边是 Meta 侧操作清单，右边是 CRM 侧实时状态。',
        'load_error': False,
        'platforms': [
            {
                'key': 'meta',
                'label': 'Meta',
                'description': 'Facebook / Instagram',
                'state': 'active',
                'state_label': '当前',
                'state_tone': 'blue',
            },
            {
                'key': 'google',
                'label': 'Google',
                'description': '搜索与展示广告',
                'state': 'locked',
                'state_label': '待开放',
                'state_tone': 'secondary',
            },
            {
                'key': 'tiktok',
                'label': 'TikTok',
                'description': '短视频广告',
                'state': 'locked',
                'state_label': '待开放',
                'state_tone': 'secondary',
            },
        ],
        'paths': [
            {
                'key': 'website_form',
                'label': '网站表单广告',
                'description': '广告 → 网站表单 → CRM 入库 → 事件回传 Meta。',
                'available': True,
                'badge': '进行中',
                'tone': 'blue',
                'progress': f'{done_count}/{len(steps)} 步已就绪',
            },
            {
                'key': 'instant_form',
                'label': '即时表单',
                'description': 'Meta 站内表单直接写入 CRM（线索不经过网站）。',
                'available': False,
                'badge': '待开放',
                'tone': 'secondary',
                'progress': '',
            },
            {
                'key': 'whatsapp_click',
                'label': 'WhatsApp 点击',
                'description': '点击广告直达会话，会话线索回传。',
                'available': False,
                'badge': '待开放',
                'tone': 'secondary',
                'progress': '',
            },
        ],
        'steps': steps,
        'summary': _summary_cards(integration, outbox, leads),
        'events_url': urls['events'],
        'platforms_url': urls['platforms'],
    }
