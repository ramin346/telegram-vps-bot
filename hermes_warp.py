"""Hermes owner-only WARP controls. Selections and confirmations are short-lived."""
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import time

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard
from warp.agent import validate

BASE=Path(__file__).resolve().parent/'warp'
PATTERN=r'^hw:[a-f0-9]{16}:(?:edit|status|restart|remove|yes|back)$'
ERRORS={
    'node':'نود فعال پاسارگارد با نصب رسمی Docker Compose پیدا نشد.',
    'layout':'مسیر Xray یا شبکه و پوشه‌های نود با نصب استاندارد سازگار نیست.',
    'ports':'پورت انتخابی روی نود در حال گوش دادن نیست. پورت داخلی ورودی VLESS را وارد کن.',
    'listener':'ورودی‌های انتخابی یا اجرای Xray تأیید نشد. عملیات برگشت اجرا شد. وضعیت نود را بررسی کن.',
    'conflict':'پورت محلی ۲۱۸۱۹ یا مسیر سرویس از قبل استفاده شده. نصب متوقف شد.',
    'drift':'تنظیمات محلی نود بعد از نصب تغییر کرده. برای جلوگیری از بازنویسی، عملیات متوقف شد.',
    'digest':'هش فایل دانلودی معتبر نیست. نصب متوقف شد.',
    'download':'دانلود یا باز کردن فایل‌های رسمی Aether و jq ناموفق بود.',
    'platform':'فقط لینوکس x86_64 و aarch64 پشتیبانی می‌شوند.',
    'tunnel':'خروجی وارپ از طریق Cloudflare تأیید نشد. مسیرهای نود تغییر نکردند.',
    'rollback':'⚠️ وضعیت بازگشت قطعی نیست. قبل از تکرار، نود و فایل .env را روی سرور بررسی کن.',
    'command':'یکی از دستورات Docker یا systemd کامل نشد. وضعیت نود را بررسی کن.',
    'invalid':'پورت، SNI یا حالت انتقال نامعتبر است.',
}
def parse(value,ssh_port):
    lines=value.strip().splitlines()
    if not 1<=len(lines)<=4 or len(value)>500:raise ValueError()
    ports=[str(int(x)) for x in re.split(r'[,،\s]+',lines[0].strip()) if x.isdecimal()]
    if len(ports)!=len(re.split(r'[,،\s]+',lines[0].strip())) or str(ssh_port) in ports:raise ValueError()
    cfg={'ports':ports,'sni':'chatgpt.com','transport':'h2','ip':'v4'}
    for key,v in zip(('sni','transport','ip'),lines[1:]):cfg[key]=v.strip().lower()
    validate(cfg)
    return cfg

def summary(cfg):
    return f"پورت‌ها  {', '.join(cfg['ports'])}\nMASQUE  {cfg['transport'].upper()}  ·  {cfg['ip']}\nSNI  {cfg['sni']}"

def script(action,cfg):
    if action not in ('apply','status','remove','restart'):raise ValueError()
    files={p:(BASE/p).read_text() for p in ('launch.sh','route.jq')}
    return ((BASE/'agent.py').read_text()+f"""
try:
    report=main({action!r},{cfg!r},{files!r})
except Exception as error:
    report={{'error':str(error) if isinstance(error,ValueError) else 'command'}}
print('HERMES_RESULT='+json.dumps(report))
""").encode()

def remote(bot,row,action,cfg):
    host,port,username,secret=row
    if secret is None and not os.getenv("SSH_KEY_PATH"):
        return "ابتدا از «سرورهای من» یک بار با SSH وصل شو و اطلاعات ورود را ذخیره کن."
    password,key=bot.ssh_auth.decode(bot.SERVER_CIPHER.decrypt(secret) if secret is not None else None)
    client=bot.connect(host,port,username,password,key,require_known_host=True)
    try:
        sudo='' if username=='root' else 'sudo -n '
        code,output=bot.run(client,sudo+'flock -n -E 76 /run/lock/telegram-pg-node.lock python3 -',
                            timeout=1000,input_data=script(action,cfg))
    finally:client.close()
    if code==76:return 'عملیات دیگری روی همین نود در جریان است.'
    if code or 'HERMES_RESULT=' not in output:return 'نتیجه دریافت نشد. Python 3، flock و sudo بدون رمز را بررسی کن.'
    r=json.loads(output.rsplit('HERMES_RESULT=',1)[1])
    if 'error' in r:return ERRORS.get(r['error'],ERRORS['command'])
    if r['ok']=='absent':return 'وارپ هرمس روی این سرور نصب نشده.'
    if r['ok']=='removed':return 'تنظیمات اصلی نود برگشت و سرویس وارپ هرمس حذف شد.'
    ok=r.get('routed',True)
    msg='مسیر وارپ روی نود فعال است.' if ok else '⚠️ فعال بودن مسیر روی نود تأیید نشد.'
    t=r.get('test')
    return msg+'\n'+summary(r['config'])+'\n'+(
        f"خروجی وارپ  {t['ip']}\nزمان درخواست  {t['ms']} ms" if t else '⚠️ خروجی وارپ پاسخ معتبر نداد.')

def buttons(state,items):
    state['token']=secrets.token_hex(8)
    return Keyboard([[Button(label,callback_data=f"hw:{state['token']}:{action}") for label,action in line] for line in items])

async def menu(message,state):
    state.pop('pending',None);state.pop('input',None)
    await message.reply_text("⚡ مدیریت وارپ نود آزمایشی\n"+state['label']+
        "\nفقط ورودی‌های VLESS موجود روی همین نود قابل انتخاب‌اند. پورت جدید ساخته نمی‌شود.",
        reply_markup=buttons(state,[[("📊 وضعیت و IP خروجی","status")],[("⚙️ نصب یا تغییر پورت و SNI","edit")],
                                    [("🔄 اتصال مجدد","restart"),("حذف و بازگشت","remove")],[("بازگشت","back")]]))

async def begin(message,data,server_id,row,bot):
    state={'id':server_id,'target':tuple(row[:3]),'expires':time.monotonic()+600,'label':bot.server_label(*row[:3])}
    data.pop('servers_token',None)
    data['hermes_warp']=state
    await menu(message,state)

def lookup(update,state,bot):
    if not state or not bot.private_operator(update) or time.monotonic()>=state['expires']:return None
    row=bot.ADMIN_DB.execute("SELECT host, port, username, secret FROM servers WHERE user_id=? AND id=?",
        (update.effective_user.id,state['id'])).fetchone()
    return row if row and tuple(row[:3])==state['target'] else None

async def confirm(message,state,action,cfg=None):
    state['pending']=(action,cfg)
    if action=='apply':
        desc='این فهرست جای همهٔ پورت‌های وارپ قبلی را می‌گیرد.\n'+summary(cfg)+'\nنود بازسازی می‌شود و اتصال‌های همین نود موقتاً قطع می‌شوند.'
    elif action=='remove':desc='وارپ حذف و مسیرهای پنل برگردانده می‌شوند. اتصال‌های نود موقتاً قطع می‌شوند.'
    else:desc='فقط سرویس وارپ دوباره راه‌اندازی می‌شود. اتصال‌های وارپ موقتاً قطع می‌شوند.'
    await message.reply_text(state['label']+'\n'+desc,reply_markup=buttons(state,[[('تأیید روی همین نود','yes'),('لغو','back')]]))

async def text(update,context,bot):
    state=context.user_data.get('hermes_warp')
    row=lookup(update,state,bot)
    if not row or not state.get('input'):
        context.user_data.pop('hermes_warp',None)
        return await update.message.reply_text('منو را دوباره باز کن.')
    try:cfg=parse(update.message.text,row[1])
    except ValueError:return await update.message.reply_text('ورودی معتبر نیست. نمونهٔ خط اول 443,8443 است. پورت SSH مجاز نیست.')
    state.pop('input')
    await confirm(update.message,state,'apply',cfg)

async def finish(message,row,action,cfg,bot):
    try:result=await asyncio.to_thread(remote,bot,row,action,cfg)
    except Exception:result='عملیات تأیید نشد. ورود SSH و کلید میزبان را در «سرورهای من» بررسی کن و وضعیت نود را دوباره بگیر.'
    await message.reply_text(bot.server_label(*row[:3])+'\n'+result,
        reply_markup=Keyboard([[Button('سرورهای من',callback_data='my_servers')]]))

async def callback(update,context,bot):
    q=update.callback_query
    _,token,action=q.data.split(':')
    data=context.user_data
    state=data.get('hermes_warp')
    row=lookup(update,state,bot)
    if not row or state.get('token')!=token:
        return await q.answer('انتخاب منقضی شده. سرور را دوباره انتخاب کن.')
    state.pop('token')
    await q.answer()
    if action=='back':
        if state.get('pending') or state.get('input'):return await menu(q.message,state)
        data.pop('hermes_warp',None)
        return await bot.show_servers(update,context)
    if action=='edit':
        state['input']=True
        return await q.message.reply_text(
            'پورت‌های ورودی VLESS را با ویرگول بفرست. برای حذف یک پورت، فقط پورت‌هایی را بفرست که باید بمانند.\n'
            'سه خط بعدی اختیاری‌اند. نمونه با تنظیمات پیش‌فرض\n443,8443\nchatgpt.com\nh2\nv4\n'
            'خط دوم دامنه یا auto، خط سوم h2 یا h3 و خط چهارم v4 یا v6 یا both است.',
            reply_markup=buttons(state,[[('بازگشت','back')]]))
    if action in ('remove','restart'):return await confirm(q.message,state,action)
    if action=='yes' and state.get('pending'):action,cfg=state.pop('pending')
    elif action=='status':cfg=None
    else:return
    data.pop('hermes_warp',None)
    await q.message.reply_text('در حال بررسی '+state['label']+' …')
    context.application.create_task(finish(q.message,row,action,cfg,bot),update=update)
