"""Spot Huashan adapter. No payment or agreement submission exists here."""
import re
import time
from dataclasses import replace
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Error as BrowserError

from config import parse_eslite_movie_keywords
from seating import plan_seats
from spot_settings import SPOT_URL, SPOT_LOGIN_URL, normalize, preferred_seats


def site_path(url):
    parts = urlsplit(url)
    return parts.path.lower() if parts.scheme == 'https' and parts.netloc == 'spot-hs.tixi.com.tw' else None


def navigation_changed(exc):
    return isinstance(exc, BrowserError) and any(message in str(exc) for message in (
        'Execution context was destroyed', 'Cannot find context with specified id'))


READ_TICKETS = """els => els.map(el => ({id:el.id, code:el.title,
    name:el.parentElement.previousElementSibling?.querySelector('.tikcet_type')?.textContent.trim() || '',
    enabled:!el.disabled && !!el.getClientRects().length, value:el.value,
    options:Array.from(el.options).filter(o=>!o.disabled && !o.hidden).map(o=>o.value)}))"""

READ_SEATS = """root => {
 const rows=Array.from(root.querySelectorAll('.seat_box ul.seat_column'));
 const occupied=rows.filter(r=>r.querySelector('li.no'));
 return occupied.flatMap((row,i)=>Array.from(row.children).flatMap((el,col)=>{
  if(el.classList.contains('empty') || el.classList.contains('no')) return [];
  const label=row.querySelector('li.no')?.textContent.match(/(\\d+)排/);
  if(!label || !/^\\d+$/.test(el.textContent.trim())) return [];
  const selectable=!!el.getAttribute('onclick') && !el.classList.contains('close') &&
     !el.classList.contains('sell') && !!el.getClientRects().length;
  const selected=el.classList.contains('select');
  return [{id:el.id,row:label[1],label:el.textContent.trim(),area:0,
    gridRow:occupied.length-1-i,gridCol:col,merged:false,
    x:100*(col+0.5)/row.children.length,y:100*(occupied.length-i-0.5)/occupied.length,
    selected,selectable,available:selectable&&!selected}];
 }));
}"""


def ticket_name(text):
    return normalize(re.sub(r'\s*NT\$\s*[\d,]+\s*元\s*$', '', text, flags=re.I))


def choose_ticket(rows, settings):
    matches = [r for r in rows if ticket_name(r['name']) == normalize(settings.spot_ticket_name)]
    if not matches and settings.spot_fallback_name:
        matches = [r for r in rows if ticket_name(r['name']) == normalize(settings.spot_fallback_name)]
    if len(matches) != 1:
        raise ValueError('主要／備用票種不存在或不唯一。')
    row = matches[0]
    if not row['id'] or not row['enabled'] or str(settings.tickets) not in row['options']:
        raise ValueError('票種不可選或張數超限，不改選其他票種。')
    if any(r is not row and r['value'] != '0' for r in rows):
        raise ValueError('其他票種已有張數，請手動確認。')
    return row


def letters(number):
    value = ''
    while number:
        number, digit = divmod(number-1, 26)
        value = chr(65+digit) + value
    return value


def seat_plan(seats, settings):
    # Use virtual alphabetic rows only inside the existing geometry planner.
    virtual = [dict(s, row=letters(int(s['row']))) for s in seats]
    prefs = ','.join(f'{letters(r)}{n}' for r,n in preferred_seats(settings.spot_preferred))
    planned = plan_seats(virtual, replace(settings, seat_preferred=prefs))
    ids = {s['id'] for s in planned}
    return [s for s in seats if s['id'] in ids]


def summary(page):
    rows = page.locator('table tr').evaluate_all("els=>els.map(el=>Array.from(el.children).map(c=>c.innerText.trim()))")
    result = {}
    for cells in rows:
        if len(cells) != 2:
            continue
        for key in ('影城', '影片', '場次時間', '座位資訊', '票種名稱'):
            if key in re.sub(r'\s+', '', cells[0]):
                if key in result:
                    raise ValueError('訂單摘要不唯一，可能有其他購物車項目。')
                result[key] = cells[1]
    return result


class SpotFlow:
    def __init__(self, settings, emit, stop, timeout=30):
        self.settings, self.emit, self.stop, self.timeout = settings, emit, stop, timeout
        self.submitted = False
        self.login_attempted = False
        self.login_pending = False
        self.arm()

    def arm(self):
        if self.submitted:
            self.emit('handoff', '已前往確認頁，不會重複加入購物車；請手動確認。')
            return
        self.page = None
        self.stage = 'home'
        self.active = True
        self.deadline = time.monotonic() + self.timeout
        self.date_queried = False
        self.target = None
        self.order = None
        self.expected_seats = None
        self.ticket = None
        self.retry_at = time.monotonic() + 30
        self.retry_notice = False
        self.search_failed = False

    def wait(self, message):
        if time.monotonic() > self.deadline:
            raise ValueError(message + '逾時，請確認設定後重新套用。')

    def tick(self, pages):
        if not self.active or self.stop.is_set():
            return
        try:
            valid = [p for p in pages if not p.is_closed() and site_path(p.url) is not None]
            if self.page is None:
                if len(valid) > 1:
                    raise ValueError('請只保留一個光點購票分頁。')
                if not valid:
                    return
                self.page = valid[0]
            page = self.page
            if page.is_closed():
                raise ValueError('光點分頁已關閉。')
            path = site_path(page.url)
            if self.search_failed and self.stage == 'home' and page.url == 'chrome-error://chromewebdata/':
                self.retry_search(page, '等待電影清單載入')
                return
            if page.locator('iframe[src*="recaptcha"]:visible, iframe[src*="hcaptcha"]:visible, iframe[src*="challenges.cloudflare.com"]:visible').count():
                self.emit('status', '請手動完成光點網頁驗證，完成後繼續')
                self.deadline = time.monotonic() + self.timeout
                return
            if path == '/member/login':
                self.date_queried = False
                self.stage = 'home'
                self.login(page)
                return
            if self.login_pending or (path and path.startswith('/member/') and not self.submitted):
                logout = page.locator('a[href]').evaluate_all("els=>els.some(a=>new URL(a.href).pathname.toLowerCase()==='/member/logout')")
                if not logout:
                    self.wait('等待登入成功')
                    return
                self.login_pending = False
                self.deadline = time.monotonic() + self.timeout
                self.retry_at = time.monotonic() + 30
                self.emit('log', '光點會員已登入，開始尋找設定電影')
                if path not in ('/', '/home/index'):
                    try:
                        page.goto(SPOT_URL, wait_until='domcontentloaded', timeout=10000)
                    except BrowserError:
                        self.search_failed = True
                        self.retry_at = time.monotonic() + 30
                        self.emit('log', '光點清單載入未完成，30 秒後再試')
                    return
            if path in ('/', '/home/index'):
                if self.submitted:
                    raise ValueError('已送出選位，不重複訂票。')
                self.home(page)
            elif path == '/booking/buy01_seat':
                self.seats(page)
            elif path == '/booking/buy02_shoppingcar':
                self.confirm(page)
            else:
                self.wait('等待光點購票頁')
        except Exception as exc:
            if self.login_pending and navigation_changed(exc):
                if time.monotonic() <= self.deadline:
                    return
                exc = ValueError('等待光點登入完成逾時，請手動確認。')
            self.active = False
            self.emit('log', f'光點流程暫停：{exc}')
            self.emit('handoff' if self.submitted else 'status', '請手動確認，不會送出付款')

    def login(self, page):
        # Never expose browser fill/click exceptions, which can contain credentials.
        try:
            if self.login_attempted:
                errors = page.locator('.field-validation-error:visible, .validation-summary-errors:visible')
                message = page.locator('input[name="Msg"]')
                if errors.count() or (message.count() == 1 and message.input_value()):
                    raise ValueError('登入未成功')
                self.wait('等待會員登入')
                return
            if not self.settings.login_email or not self.settings.login_password:
                self.emit('status', '請在會員登入設定填妥帳密，或手動登入光點會員')
                self.login_pending = True
                self.deadline = time.monotonic() + self.timeout
                return
            forms = page.locator('form:visible').filter(has=page.get_by_placeholder('會員帳號', exact=True))
            if forms.count() != 1:
                self.wait('等待會員登入表單')
                return
            form = forms
            action = urljoin(page.url, form.get_attribute('action') or page.url)
            if site_path(action) != '/member/login' or (form.get_attribute('method') or '').lower() != 'post':
                raise ValueError('登入表單來源不符')
            account = form.get_by_placeholder('會員帳號', exact=True)
            password = form.locator('input[type="password"][placeholder="密碼"]')
            submit = form.get_by_role('button', name='登入帳號', exact=True)
            if any(el.count() != 1 or not el.is_visible() or not el.is_enabled() for el in (account, password, submit)):
                raise ValueError('登入欄位不明確')
            if self.stop.is_set():
                return
            self.login_attempted = True
            self.login_pending = True
            account.fill(self.settings.login_email, timeout=3000)
            password.fill(self.settings.login_password, timeout=3000)
            if self.stop.is_set():
                return
            self.deadline = time.monotonic() + self.timeout
            submit.click(timeout=3000, no_wait_after=True)
            self.emit('log', '已送出光點會員登入，等待網站確認')
        except Exception as exc:
            if self.login_pending and navigation_changed(exc):
                raise
            raise ValueError('光點登入未完成，請手動檢查帳密或驗證；不會自動重送登入。') from None

    def retry_search(self, page, reason):
        if not self.retry_notice:
            self.emit('status', reason + '；每 30 秒重新整理尋找')
            self.retry_notice = True
        if time.monotonic() < self.retry_at or self.stop.is_set():
            return
        self.date_queried = False
        self.search_failed = False
        try:
            if page.url == 'chrome-error://chromewebdata/':
                page.goto(SPOT_URL, wait_until='domcontentloaded', timeout=10000)
            else:
                page.reload(wait_until='domcontentloaded', timeout=10000)
            self.emit('log', '光點重新整理電影清單')
        except BrowserError:
            self.search_failed = True
            self.emit('log', '光點清單載入未完成，30 秒後再試')
        finally:
            self.retry_at = time.monotonic() + 30

    def home(self, page):
        if self.stage == 'seat':
            self.wait('等待場次導頁')
            return
        if self.search_failed:
            self.retry_search(page, '等待電影清單載入')
            return
        if not self.date_queried:
            control = page.locator('#selectDate')
            if control.count() != 1:
                self.retry_search(page, '等待日期選單')
                return
            options = control.locator('option').evaluate_all('els=>els.filter(o=>!o.disabled).map(o=>o.value)')
            if self.settings.showtime not in options:
                self.retry_search(page, '目前沒有設定日期的場次')
                return
            control.select_option(value=self.settings.showtime)
            self.date_queried = True
            self.deadline = time.monotonic() + self.timeout
            try:
                page.locator('#dateSelect').click(timeout=3000)
            except BrowserError:
                self.search_failed = True
            self.retry_at = time.monotonic() + 30
            self.emit('log', f'光點已查詢日期：{self.settings.showtime}')
            return
        groups = page.locator('.movie_times').evaluate_all("els=>els.map(el=>({text:el.parentElement.innerText, sessions:Array.from(el.querySelectorAll('a[onclick]')).map(a=>({text:a.innerText.trim(),action:a.getAttribute('onclick')}))}))")
        words = parse_eslite_movie_keywords(self.settings.eslite_movie)
        matches = [g for g in groups if any(w in normalize(g['text']) for w in words)]
        if not matches:
            self.retry_search(page, '尚未找到設定電影')
            return
        if len(matches) != 1:
            raise ValueError('多部電影符合關鍵字，請縮小範圍。')
        sessions = []
        for item in matches[0]['sessions']:
            stamp = re.search(r"SetCorp\('([^']+)'\)", item['action'] or '')
            if not stamp:
                continue
            date_time = re.match(r'(\d{4}/\d{2}/\d{2}) (\d{2}:\d{2}):\d{2}_', stamp[1])
            if date_time and date_time[1].replace('/', '-') == self.settings.showtime:
                sessions.append(dict(item, time=date_time[2]))
        timed = [s for s in sessions if s['time'] == self.settings.eslite_time]
        choices = timed or sorted(sessions, key=lambda s:s['time'])
        if not choices:
            self.retry_search(page, '尚未找到可售場次')
            return
        chosen = choices[0 if self.settings.session_position == 'first' else -1]
        if sum(s['time'] == chosen['time'] for s in choices) != 1:
            raise ValueError('同時間有多個影廳，請手動選場次。')
        locator = page.locator('.movie_times a[onclick]').filter(has_text=re.compile('^'+re.escape(chosen['text'])+'$'))
        candidates = [a for a in locator.all() if a.get_attribute('onclick') == chosen['action']]
        if len(candidates) != 1:
            raise ValueError('場次連結不唯一。')
        self.target = chosen['time']
        self.deadline = time.monotonic() + self.timeout
        self.stage = 'seat'
        candidates[0].click(timeout=3000)
        self.emit('log', f'光點已選擇場次：{self.settings.showtime} {self.target}')

    def seats(self, page):
        if self.submitted:
            self.wait('等待確認頁')
            return
        order = summary(page)
        words = parse_eslite_movie_keywords(self.settings.eslite_movie)
        stamp = order.get('場次時間', '')
        if (not any(w in normalize(order.get('影片','')) for w in words)
                or not stamp.startswith(self.settings.showtime.replace('-', '/'))
                or (self.target and self.target not in stamp) or '光點華山' not in order.get('影城','')):
            raise ValueError('目前電影、日期、影廳或時間與設定不符。')
        if not self.target:
            raise ValueError('請從時刻表開始，避免誤用手動選取的場次。')
        rows = page.locator('select[onchange]').evaluate_all(READ_TICKETS)
        ticket = choose_ticket(rows, self.settings)
        control = page.locator('[id="'+ticket['id']+'"]')
        if control.input_value() != str(self.settings.tickets):
            control.select_option(value=str(self.settings.tickets), timeout=3000)
            self.emit('log', f'光點票種：{ticket["name"]}，{self.settings.tickets} 張')
            self.deadline = time.monotonic() + self.timeout
            return
        root = page.locator('#seat')
        seats = root.evaluate(READ_SEATS)
        selected = [s for s in seats if s['selected']]
        if self.settings.seat_mode == 'manual':
            if len(selected) != self.settings.tickets:
                self.emit('status', '請手動選足光點座位，選足後自動前往確認頁')
                return
            planned = selected
        else:
            planned = seat_plan(seats, self.settings)
            if any(s['id'] not in {p['id'] for p in planned} for s in selected):
                raise ValueError('已有其他座位被選取，請手動確認。')
            for seat in planned:
                if not seat['selected']:
                    if self.stop.is_set():
                        return
                    page.locator('[id="'+seat['id']+'"]').click(timeout=3000)
                    self.emit('log', f'光點選位：{seat["row"]}排{seat["label"]}號')
                    return
        if len(planned) != self.settings.tickets or any(not s['selectable'] for s in planned):
            raise ValueError('座位不足或不可操作。')
        latest = page.locator('select[onchange]').evaluate_all(READ_TICKETS)
        if choose_ticket(latest, self.settings)['value'] != str(self.settings.tickets) or summary(page) != order:
            raise ValueError('票種、張數或場次已變更。')
        self.expected_seats = {(int(s['row']),int(s['label'])) for s in planned}
        self.ticket, self.order = ticket_name(ticket['name']), order
        if self.stop.is_set():
            return
        self.submitted = True
        self.deadline = time.monotonic() + self.timeout
        page.locator('#GoNext').click(timeout=3000)

    def confirm(self, page):
        if not self.submitted or self.order is None:
            raise ValueError('不是本次流程建立的購物車，請手動確認。')
        order = summary(page)
        for key in ('影片', '影城', '場次時間'):
            if normalize(order.get(key,'')) != normalize(self.order[key]):
                raise ValueError('確認頁場次資訊不符。')
        seats = re.findall(r'(\d+)排\s*(\d+)號', order.get('座位資訊',''))
        ticket = order.get('票種名稱','')
        count = re.search(r'[X×x]\s*(\d+)\s*張', ticket)
        if ({tuple(map(int,s)) for s in seats} != self.expected_seats or len(seats) != self.settings.tickets
                or not count or int(count[1]) != self.settings.tickets
                or normalize(ticket.split('．')[0].strip()) != self.ticket):
            raise ValueError('確認頁票種、張數或座位不符。')
        if page.get_by_role('link', name='前往付款', exact=True).count() != 1:
            raise ValueError('未找到唯一付款入口。')
        self.active = False
        self.emit('handoff', '光點已到確認付款入口；未勾選條款、未送出付款。請手動核對費用及發票。')


def run_worker(worker):
    import queue
    from playwright.sync_api import sync_playwright, Error
    from config import settings_path
    from edge_session import desktop_edge
    with sync_playwright() as pw:
        with desktop_edge(pw, SPOT_LOGIN_URL, settings_path().parent / 'spot-edge-profile', worker.stop_event) as browser:
            if browser is None:
                return
            flow = SpotFlow(worker.settings, worker.emit, worker.stop_event)
            worker.emit('log', '光點使用專用 Edge 視窗，從會員登入開始；程式只操作到選位後的確認頁。')
            while browser.is_connected() and not worker.stop_event.is_set():
                pages = [p for c in browser.contexts for p in c.pages if not p.is_closed()]
                if not pages:
                    break
                try:
                    worker.commands.get_nowait()
                    flow.arm()
                except queue.Empty:
                    pass
                flow.tick(pages)
                try:
                    pages[0].wait_for_timeout(300)
                except Error:
                    if not browser.is_connected():
                        break
