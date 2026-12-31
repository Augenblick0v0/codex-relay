"""Keep provider text in memory only. Persist a closed vocabulary of evidence."""
import json
import re
from . import gateway

LIMITS = {
    'quota_exceeded': ('account','当期额度受限，请核实余额、预占及复核状态'),
    'rate_limit_exceeded': ('destination','请求频率过高，遵守平台退避时间'),
    'capacity_exceeded': ('platform','平台容量不足，等待容量恢复'),
    'daily_quota': ('account','等待日额重置后重新核对'),
    'trial_quota': ('account','等待试用额度释放或判卷'),
    'concurrency_limit': ('destination','核对在途任务和剩余槽位'),
    'reservation_limit': ('account','核对预占和输出上限'),
    'efficiency_limit': ('account','核对平台产出效率和限制'),
    'new_user_pool': ('platform','等待新人池恢复'),
    'service_incident': ('platform','等待平台事故解除'),
}
ALIASES = {'daily_limit':'daily_quota',
           'concurrency_exceeded':'concurrency_limit','trial_limit':'trial_quota',
           'max_output_tokens':'reservation_limit','low_efficiency':'efficiency_limit',
           'newbie_pool':'new_user_pool','overloaded':'service_incident'}
BAD = {'invalid_parameter','call_limit','unsupported_content','invalid_tool',
       'invalid_reasoning','safety_lock'}
BAD_FIELDS = {
    'reasoning.effort':'reasoning_effort', 'reasoning_effort':'reasoning_effort',
    'reasoning.context':'reasoning_context', 'tool_choice':'tool_choice',
    'tools':'tools', 'additional_tools':'tools', 'input':'input',
    'instructions':'instructions', 'max_output_tokens':'max_output_tokens',
}
BAD_HINTS = {
    'reasoning_effort':('reasoning.effort','reasoning_effort','reasoning effort','推理强度','推理档位'),
    'reasoning_context':('reasoning.context','思考密文','加密上下文','encrypted reasoning'),
    'tool_choice':('tool_choice','tool choice','工具选择'),
    'tools':('additional_tools','server-side tools','服务端搜索或执行工具','工具定义','工具列表'),
    'instructions':('system instructions','developer instructions','系统指令'),
    'max_output_tokens':('max_output_tokens','最大输出上限'),
    'input':('input format','输入格式'),
}


def _bad_field(param, message):
    """Only keep known field names. Quoted values may contain user material."""
    if isinstance(param, str) and param in BAD_FIELDS:
        return BAD_FIELDS[param], 'structured'
    if isinstance(message, str):
        lowered = message.lower()
        matches = [k for k, phrases in BAD_HINTS.items() if any(p in lowered for p in phrases)]
        if len(matches) == 1:
            return matches[0], 'hint'
    return None, 'status'
REJECTIONS = {
    'auto_review_not_allowed': ('自动审批未开放','本人核对隔离客户端 approvals_reviewer 用户审批设置，保留主控复核'),
    'unsupported_client': ('客户端不受支持','核对平台允许的客户端和接入方式'),
    'account_suspended': ('账号被暂停','查看账号状态，向平台确认解除条件'),
    'invalid_api_key': ('密钥无效','核对当前上游对应的 API Key 和有效期'),
    'insufficient_permissions': ('权限不足','核对密钥权限和账号授权范围'),
    'model_not_allowed': ('未授权使用该模型','核对所选模型与允许使用的模型列表'),
    'region_not_supported': ('当前地区不受支持','核对平台服务地区及合规要求，保持暂停'),
    'ip_not_allowed': ('来源地址未获授权','核对平台的来源地址授权规则'),
    'gateway_challenge': ('网关要求验证','联系上游确认 API 接入要求，保持暂停'),
}
# Only inspect the provider's designated message field. Never retain its text.
REJECTION_MESSAGES = {
    'unsupported_client': ('unsupported client','client not supported','不支持的客户端','客户端不受支持',
                           '仅支持受支持的编程客户端','仅支持编程客户端'),
    'account_suspended': ('account suspended','account has been suspended','账号已暂停','账号被封禁',
                          '账号因长期对话通过率过低已暂停 api 调用'),
    'invalid_api_key': ('invalid api key','incorrect api key provided','无效的 api key','密钥无效'),
    'model_not_allowed': ('model not allowed','无权使用该模型','没有权限使用该模型'),
    'insufficient_permissions': ('insufficient permissions','权限不足'),
}

def _rejection(code, message, challenge):
    if challenge:
        return 'gateway_challenge','header'
    if code in REJECTIONS or code in LIMITS:
        return code,'structured'
    if isinstance(message,str):
        text=message.lower()
        matches=[name for name,phrases in REJECTION_MESSAGES.items()
                 if any(phrase in text for phrase in phrases)]
        if len(matches)==1:
            return matches[0],'hint'
    return None,'status'

def safe_id(value):
    if isinstance(value,str) and re.fullmatch(r'[a-zA-Z0-9_:.\-]{1,128}',value):
        try:
            gateway.check_text(value)
            if not value.lower().startswith(('sk-','ghp_','bearer','cookie')):
                return value
        except gateway.Blocked:
            pass
    return None

def classify(status,body=b'',retry=None,*,challenge=False):
    code=''
    message=None
    param=None
    evidence=None
    summary='HTTP '+str(status)
    try:
        payload=json.loads(body[:8192])
        err=payload.get('error',payload)
        if isinstance(err,str):
            err={'message':err}
        message=err.get('message')
        param=err.get('param')
        code=err.get('code') or err.get('type')
        if not isinstance(code,str):
            code=''
    except (ValueError,AttributeError,TypeError,RecursionError):
        pass
    name='http_'+str(status)
    scope,action='task','核对请求与平台返回，禁止自动重放'
    confidence='status'
    if status==429:
        key=ALIASES.get(code,code)
        if key in LIMITS:
            name,confidence=key,'structured'
            scope,action=LIMITS[name]
        else:
            scope,action='destination','限流原因未知，请核对额度、并发与平台状态'
    elif status==400 and code in ('secret_detected', 'api_key_detected', 'credential_detected'):
        name,confidence='sensitive_material_rejected','structured'
        summary+=' · 平台拒绝含疑似凭据的材料'
        action='停止相关材料外发，不重试原请求。核查来源、授权和凭据风险'
    elif status==400:
        field,source=_bad_field(param,message)
        if code in BAD:
            name,confidence=code,'structured'
            action='检查配置、调用预算与工具参数。敏感内容需隔离复核'
        if field:
            if code not in BAD:
                name,confidence='invalid_parameter',source
            evidence=source+'/'+field
            summary+=(' · 可能涉及 ' if source=='hint' else ' · ')+field
            if code not in ('safety_lock','call_limit'):
                action='核对上游对 '+field+' 的要求，保留原始调用记录'
        elif code not in BAD:
            evidence='unrecognized_body' if body else 'no_body'
    elif status in (401,403):
        scope,action='destination','核对认证、账号状态及客户端授权，不自动更换线路'
        reason,confidence=_rejection(code,message,challenge and status==403)
        if reason:
            name=reason
            if name in LIMITS:
                action=LIMITS[name][1]
                label=name
            else:
                label,action=REJECTIONS[name]
            summary+=(' · 可能为' if confidence=='hint' else ' · ')+label
        elif not body:
            evidence='no_body'
        elif isinstance(body,bytes) and body.lstrip().lower().startswith((b'<!doctype html',b'<html')):
            evidence='html'
        else:
            evidence='unrecognized_body'
    elif status in (502,503,524):
        scope,action='destination','服务异常或响应超时，检查副作用与账单'
    delay=int(retry) if isinstance(retry,str) and re.fullmatch('[0-9]{1,6}',retry) else None
    return dict(code=name,stage='upstream',message=summary,
                action=action,confidence=confidence,evidence=evidence or confidence,
                meta=dict(scope=scope,retry_after=delay))

_SENSITIVE_RESPONSE = frozenset(name for name, _ in gateway._SENSITIVE_RULES)
_PROTOCOL_RESPONSE = frozenset("""
    invalid_usage response_incomplete incomplete_response response_failed response_error
    unsupported_content_type too_large too_deep invalid_body empty_response invalid_encoding
    invalid_text control_character invalid_json duplicate_key invalid_response invalid_sse
    unsupported_response_event trailing_data conflicting_output invalid_item invalid_content invalid_arguments
    invalid_tool invalid_role unsupported_content unsupported_item duplicate_call unknown_field
""".split())


def response_rejection(rule):
    """Closed diagnostic codes only. Never copy provider text or exception details."""
    if rule == 'sensitive_tool_arguments':
        code, message = 'sensitive_response', '工具参数需要改写，已拒绝执行'
        action = '核对工具参数命中的规则，保持原请求不重放'
    elif rule in _SENSITIVE_RESPONSE:
        code, message = 'sensitive_response', '响应触发敏感内容检查'
        action = '核对命中的隐私规则，勿转交未检查内容'
    elif rule == 'invalid_usage':
        code, message = 'usage_unknown', '用量缺失或计数不一致'
        action = '核对平台用量和当前任务预算'
    elif rule in ('response_incomplete','incomplete_response','response_failed','response_error'):
        code, message = 'response_incomplete', '上游未返回成功终态'
        action = '查看上游请求记录和终态，勿重复提交'
    else:
        code, message = 'response_protocol', '响应格式无法安全交付'
        action = '按规则编号核对响应格式，勿重放已发送请求'
    evidence = rule if (rule in _SENSITIVE_RESPONSE or rule in _PROTOCOL_RESPONSE
                        or rule == 'sensitive_tool_arguments') else 'unknown_rule'
    return dict(stage='response', code=code, evidence=evidence, confidence='local',
                message=message+' · '+evidence, action=action, meta=dict(scope='task'))


def incident(db,key,stage,code,action='核对任务记录和验证报告'):
    row=db.ledger.current_session(*key)
    db.ledger.record_error(row['session_id'] if row else None,stage=stage,
                           code=code,message=code,action=action,confidence='local')
