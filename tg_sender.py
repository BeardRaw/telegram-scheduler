import asyncio
import os
import time
import random
from datetime import datetime, timedelta, timezone
from aiohttp import web
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError
import qrcode

# ---------- КОНФИГ ----------
import os

# Чтение API_ID и API_HASH из переменных окружения
API_ID = int(os.getenv("API_ID", 0))
API_HASH = os.getenv("API_HASH", "")

if API_ID == 0 or API_HASH == "":
    print("⚠️ Не заданы API_ID и API_HASH. Установите их в переменных окружения или в файле .env")
    print("Получите ключи на my.telegram.org")
    # Можно принудительно выйти или использовать заглушки, но лучше выбросить исключение
    exit(1)
SESSION_FILE = "session.txt"
PORT = 44400
TZ_OFFSET = 3 * 3600  # UTC+3

# ---------- СОСТОЯНИЕ ----------
state = {
    'scheduled': {},
    'msg_counter': 0,
    'is_ready': False,
    'random_to_msg': {},
    'pending_short': [],
    'users': [],   # для выпадающего списка пользователей
    'groups': [],  # для выпадающего списка групп и каналов
}

# ---------- КЛИЕНТ ----------
client = TelegramClient(StringSession(), API_ID, API_HASH)

# ---------- УТИЛИТЫ ВРЕМЕНИ ----------
def format_time(ts):
    if ts is None:
        return '-'
    dt = datetime.fromtimestamp(ts + TZ_OFFSET, tz=timezone.utc)
    return dt.strftime('%d.%m.%Y %H:%M:%S') + f'.{int((ts % 1)*1000):03d}'

def parse_datetime(s):
    try:
        date_part, time_part = s.strip().split(' ')
        day, month, year = map(int, date_part.split('.'))
        if '.' in time_part:
            time_part, ms_part = time_part.split('.')
        else:
            ms_part = '000'
        h, m, sec = map(int, time_part.split(':'))
        ms = int(ms_part.ljust(3, '0')[:3])
        dt = datetime(year, month, day, h, m, sec, ms*1000, tzinfo=timezone.utc)
        dt = dt - timedelta(seconds=TZ_OFFSET)
        return dt.timestamp()
    except Exception:
        return None

def format_ms(ms):
    if ms is None:
        return '-'
    sign = '-' if ms < 0 else ''
    ms_abs = abs(ms)
    if ms_abs < 1000:
        return f'{sign}{ms_abs}мс'
    return f'{sign}{ms_abs/1000:.2f}с'

def delay_class(val, fast, slow):
    if val is None:
        return ''
    a = abs(val)
    if a < fast:
        return 'fast'
    if a < slow:
        return 'normal'
    return 'slow'

def escape_html(s):
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')

# ---------- ПЛАНИРОВЩИК ----------
async def schedule_message(msg_id):
    msg = state['scheduled'].get(msg_id)
    if not msg or msg['sent'] or msg.get('error'):
        return
    now = time.time()
    delay = msg['scheduled_at'] - now
    if delay <= 0:
        await fire_message(msg_id)
        return
    if delay > 2:
        await asyncio.sleep(delay - 2)
    while time.time() < msg['scheduled_at']:
        await asyncio.sleep(0.001)
    await fire_message(msg_id)

async def fire_message(msg_id):
    msg = state['scheduled'].get(msg_id)
    if not msg or msg['sent'] or msg.get('error'):
        return
    if not state['is_ready']:
        asyncio.create_task(delayed_fire(msg_id, 0.1))
        return

    try:
        random_id = random.getrandbits(63)
        msg['random_id'] = random_id
        state['random_to_msg'][str(random_id)] = msg_id

        sent_at = time.time()
        msg['sent_at'] = sent_at

        target = int(msg['target_id']) if msg['target_id'].lstrip('-').isdigit() else msg['target_id']
        # Убираем random_id, если вы не обновили telethon до последней версии.
        # Если обновили (pip install --upgrade telethon), можно оставить:
        # result = await client.send_message(target, msg['message'], random_id=random_id)
        result = await client.send_message(target, msg['message'])

        api_response_at = time.time()
        tg_date = result.date.timestamp() if result.date else None

        msg['sent'] = True
        msg['api_response_at'] = api_response_at
        if tg_date and not msg.get('tg_date'):
            msg['tg_date'] = tg_date
        msg['telegram_msg_id'] = result.id

        print(f"\n📤 [{msg_id}] ========== ОТПРАВЛЕНО ==========")
        print(f"   ⏰ План: {format_time(msg['scheduled_at'])}")
        print(f"   📤 Факт: {format_time(sent_at)} (Δ sched: {(sent_at - msg['scheduled_at'])*1000:.0f}мс)")
        print(f"   🔄 API:  {format_time(api_response_at)} (Δ api: {(api_response_at - sent_at)*1000:.0f}мс)")
        print(f"   📡 TG:   {format_time(tg_date)} (секундная точность)")
        print(f"   📝 TG ID: {result.id}, Random ID: {random_id}")

        for idx, pend in enumerate(state['pending_short']):
            if pend['id'] == result.id:
                msg['update_received_at'] = pend['update_received_at']
                if pend.get('tg_date'):
                    msg['tg_date'] = pend['tg_date']
                msg['delivered'] = True
                msg['update_type'] = msg.get('update_type', '') + '+ShortSent'
                del state['pending_short'][idx]
                print(f"   ✅ Подтверждено из буфера (Σ {(msg['update_received_at'] - sent_at)*1000:.0f}мс)")
                break

        if not msg.get('delivered'):
            asyncio.create_task(timeout_update(msg_id))

    except Exception as e:
        msg['error'] = str(e)
        msg['sent'] = True
        print(f"   ❌ [{msg_id}] Ошибка: {e}")

async def delayed_fire(msg_id, delay):
    await asyncio.sleep(delay)
    await fire_message(msg_id)

async def timeout_update(msg_id):
    await asyncio.sleep(10)
    msg = state['scheduled'].get(msg_id)
    if msg and not msg.get('delivered'):
        msg['delivered'] = True
        msg['update_type'] = msg.get('update_type', '') + '+TIMEOUT'
        print(f"   ⚠️ [{msg_id}] TIMEOUT: update не получен за 10с")

# ---------- ОБРАБОТЧИК ОБНОВЛЕНИЙ ----------
@client.on(events.Raw)
async def raw_handler(event):
    # Можно доработать для сбора подтверждений
    pass

# ---------- ВЕБ-СЕРВЕР ----------
async def handle_index(request):
    now = time.time()
    messages = list(state['scheduled'].values())

    # Формируем выпадающий список
    users_options = ''
    for u in state['users']:
        users_options += f'<option value="{escape_html(u["id"])}">{escape_html(u["name"])}</option>'
    groups_options = ''
    for g in state['groups']:
        groups_options += f'<option value="{escape_html(g["id"])}">{escape_html(g["name"])}</option>'

    rows = ''
    for msg in sorted(messages, key=lambda x: x['id'], reverse=True):
        status = 'sent' if msg.get('delivered') else ('error' if msg.get('error') else ('sending' if msg.get('sent') else 'pending'))
        status_text = '✅ Доставлено' if msg.get('delivered') else ('❌ Ошибка' if msg.get('error') else ('📤 Отправляется' if msg.get('sent') else '⏳ Ожидает'))
        scheduler_lag = (msg['sent_at'] - msg['scheduled_at'])*1000 if msg.get('sent_at') else None
        api_delay = (msg['api_response_at'] - msg['sent_at'])*1000 if msg.get('sent_at') and msg.get('api_response_at') else None
        total_delay = (msg['update_received_at'] - msg['sent_at'])*1000 if msg.get('update_received_at') and msg.get('sent_at') else None

        rows += f'''
        <tr class="{status}">
            <td>{msg['id']}</td>
            <td>{escape_html(msg['target_id'])}</td>
            <td>{escape_html(msg['message'][:30])}</td>
            <td><span class="status-badge {status}">{status_text}</span></td>
            <td>{format_time(msg['scheduled_at'])}</td>
            <td>{format_time(msg.get('sent_at'))}</td>
            <td>{format_time(msg.get('api_response_at'))}</td>
            <td>{format_time(msg.get('tg_date'))}</td>
            <td>{format_time(msg.get('update_received_at'))}</td>
            <td class="delay-cell {delay_class(scheduler_lag, 10, 50)}">{format_ms(scheduler_lag)}</td>
            <td class="delay-cell {delay_class(api_delay, 500, 2000)}">{format_ms(api_delay)}</td>
            <td class="delay-cell {delay_class(total_delay, 500, 2000)}"><strong>{format_ms(total_delay)}</strong></td>
            <td>{msg.get('telegram_msg_id', '-')}</td>
            <td>{msg.get('update_type', '-')}</td>
        </tr>
        '''

    html = f'''<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"><title>Telegram Scheduler (QR)</title>
<style>
    body {{ font-family: Arial; background: #1a1a2e; color: #fff; padding: 20px; }}
    .container {{ max-width: 1400px; margin: 0 auto; }}
    .header {{ background: #0088cc; border-radius: 16px; padding: 20px; text-align: center; }}
    .grid {{ display: grid; grid-template-columns: 350px 1fr; gap: 20px; }}
    .panel {{ background: rgba(255,255,255,0.05); border-radius: 16px; padding: 20px; }}
    .form-group {{ margin-bottom: 15px; }}
    label {{ display: block; color: #aaa; }}
    input, select, textarea {{ width: 100%; padding: 10px; background: rgba(0,0,0,0.3); border: 1px solid #444; border-radius: 8px; color: #fff; }}
    select option {{ background: #1a1a2e; }}
    .btn {{ background: #4facfe; border: none; padding: 14px; border-radius: 8px; color: #000; font-weight: bold; cursor: pointer; width: 100%; }}
    .btn:hover {{ background: #00f2fe; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th {{ background: rgba(79,172,254,0.2); color: #4facfe; padding: 8px; }}
    td {{ padding: 6px; border-bottom: 1px solid #333; }}
    .status-badge {{ padding: 4px 8px; border-radius: 4px; font-weight: bold; }}
    .status-badge.sent {{ background: rgba(0,255,136,0.2); color: #00ff88; }}
    .status-badge.pending {{ background: rgba(255,193,7,0.2); color: #ffc107; }}
    .status-badge.sending {{ background: rgba(79,172,254,0.3); color: #4facfe; }}
    .status-badge.error {{ background: rgba(255,71,87,0.2); color: #ff4757; }}
    .delay-cell.fast {{ color: #00ff88; }}
    .delay-cell.normal {{ color: #ffc107; }}
    .delay-cell.slow {{ color: #ff4757; }}
    .input-hint {{ font-size: 11px; color: #666; margin-top: 4px; }}
</style>
</head>
<body>
<div class="container">
    <div class="header"><h1>📨 Telegram Scheduler (QR-вход)</h1></div>
    <div class="grid">
        <div class="panel">
            <h2>📝 Новое сообщение</h2>
            <form method="POST" action="/send">
                <div class="form-group">
                    <label>⏰ Время (UTC+3, ДД.ММ.ГГГГ ЧЧ:ММ:СС.мс)</label>
                    <input type="text" name="datetime" value="{format_time(time.time() + 30)}" placeholder="18.06.2026 22:00:00.000">
                    <div class="input-hint">Пример: 18.06.2026 22:00:00.000</div>
                </div>
                <div class="form-group">
                    <label>🎯 Получатель</label>
                    <select name="targetId">
                        <option value="">-- Выберите --</option>
                        {f'<optgroup label="👤 Пользователи">{users_options}</optgroup>' if users_options else ''}
                        {f'<optgroup label="👥 Группы и каналы">{groups_options}</optgroup>' if groups_options else ''}
                    </select>
                    <div class="input-hint">Выберите чат из списка</div>
                </div>
                <div class="form-group">
                    <label>💬 Сообщение</label>
                    <textarea name="message" rows="3" placeholder="Текст..."></textarea>
                </div>
                <button type="submit" class="btn">💾 Запланировать</button>
            </form>
        </div>
        <div class="panel">
            <h2>📋 Отслеживание</h2>
            <table>
                <thead><tr>
                    <th>ID</th><th>Получатель</th><th>Сообщение</th><th>Статус</th>
                    <th>План</th><th>Отправка</th><th>API</th><th>TG</th><th>Update</th>
                    <th>Δ Sched</th><th>Δ API</th><th>Σ Полная</th><th>TG ID</th><th>Update тип</th>
                </tr></thead>
                <tbody>{rows}</tbody>
            </table>
        </div>
    </div>
</div>
</body>
</html>'''
    return web.Response(text=html, content_type='text/html')

async def handle_send(request):
    data = await request.post()
    dt_str = data.get('datetime')
    target = data.get('targetId')
    message = data.get('message')
    now = time.time()
    scheduled_at = parse_datetime(dt_str)
    if not scheduled_at or scheduled_at < now:
        raise web.HTTPFound('/')
    if target and message:
        state['msg_counter'] += 1
        msg_id = state['msg_counter']
        state['scheduled'][msg_id] = {
            'id': msg_id,
            'scheduled_at': scheduled_at,
            'target_id': target,
            'message': message,
            'sent': False,
            'delivered': False,
            'error': None,
            'created_at': now,
            'sent_at': None,
            'api_response_at': None,
            'tg_date': None,
            'update_received_at': None,
            'telegram_msg_id': None,
            'random_id': None,
            'update_type': None
        }
        print(f"💾 [{msg_id}] Запланировано: {format_time(scheduled_at)} (через {scheduled_at-now:.1f}с)")
        asyncio.create_task(schedule_message(msg_id))
    raise web.HTTPFound('/')

async def handle_api(request):
    return web.json_response(list(state['scheduled'].values()))

app = web.Application()
app.router.add_get('/', handle_index)
app.router.add_post('/send', handle_send)
app.router.add_get('/api/messages', handle_api)

# ---------- АВТОРИЗАЦИЯ ПО QR ----------
async def auth_qr():
    print("\n🔐 QR-вход в Telegram")
    print("Откройте Telegram на телефоне: Настройки → Устройства → Привязать устройство")
    print("И отсканируйте QR-код, который появится ниже.\n")

    await client.connect()
    qr_login = await client.qr_login()

    url = qr_login.url
    print("Генерируем QR-код...")

    qr = qrcode.QRCode(box_size=1, border=1)
    qr.add_data(url)
    qr.make(fit=True)
    qr.print_ascii(invert=True)

    print(f"\nИли перейдите по ссылке (если QR не отображается): {url}")
    print("\n⏳ Ожидание сканирования... (QR-код обновляется автоматически)")

    while True:
        try:
            await qr_login.wait(timeout=2)
            break
        except asyncio.TimeoutError:
            continue
        except SessionPasswordNeededError:
            print("\n🔑 Для этого аккаунта включена двухфакторная аутентификация.")
            password = input("Введите пароль 2FA: ").strip()
            if password:
                await client.sign_in(password=password)
                print("✅ Пароль принят, вход выполнен.")
                break
            else:
                print("❌ Пароль не введён. Попробуйте снова.")
                return False
        except Exception as e:
            print(f"❌ Ошибка: {e}")
            return False

    with open(SESSION_FILE, 'w') as f:
        f.write(client.session.save())
    print("✅ Авторизация успешна!")
    return True

# ---------- ЗАПУСК ----------
async def main():
    print("\n🚀 ========== ЗАПУСК TELEGRAM SCHEDULER (QR) ==========\n")
    print(f"🕐 Часовой пояс: UTC+3")
    print(f"⏱️ Текущее время: {format_time(time.time())}\n")

    # Загрузка сессии
    if os.path.exists(SESSION_FILE):
        with open(SESSION_FILE, 'r') as f:
            session_str = f.read()
        client.session = StringSession(session_str)
        try:
            await client.connect()
            me = await client.get_me()
            if me:
                print(f"✅ Уже авторизованы как {me.first_name} (@{me.username or 'без username'})")
                state['is_ready'] = True
            else:
                raise Exception("Сессия невалидна")
        except Exception:
            print("⚠️ Старая сессия не подходит, удаляем и входим заново.")
            os.remove(SESSION_FILE)
            if not await auth_qr():
                print("❌ Не удалось авторизоваться. Выход.")
                return
    else:
        if not await auth_qr():
            print("❌ Не удалось авторизоваться. Выход.")
            return

    # Загрузка диалогов и заполнение списков для выбора
    print("📡 Загрузка диалогов...")
    dialogs = await client.get_dialogs()
    state['users'] = []
    state['groups'] = []
    for dialog in dialogs:
        if dialog.is_user:
            name = dialog.name or 'Без имени'
            state['users'].append({'id': str(dialog.id), 'name': name})
        elif dialog.is_group or dialog.is_channel:
            name = dialog.name or 'Без названия'
            state['groups'].append({'id': str(dialog.id), 'name': name})

    print(f"👤 Пользователей: {len(state['users'])}")
    print(f"👥 Групп/каналов: {len(state['groups'])}")

    state['is_ready'] = True

    # Запуск веб-сервера
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, 'localhost', PORT)
    await site.start()
    print(f"\n🌐 ========== СЕРВЕР ЗАПУЩЕН ==========")
    print(f"📍 URL: http://localhost:{PORT}")
    print(f"✨ Система готова! (QR-вход, выбор чата из списка)\n")
    print("👉 Теперь можно выбирать чат из выпадающего списка на веб-странице.")
    print("👉 Сообщения будут отправляться от вашего имени.\n")

    await client.run_until_disconnected()

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n👋 Выход...")
