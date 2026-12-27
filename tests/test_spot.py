import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from playwright.sync_api import sync_playwright
from config import Settings, save_settings, load_settings
from spot_settings import SPOT_URL, SPOT_LOGIN_URL, SPOT_TICKETS, preferred_seats
from spot import SpotFlow, READ_SEATS, seat_plan, choose_ticket, run_worker, BrowserError


def settings(**kwargs):
    return Settings(url=SPOT_URL, eslite_movie='測試片', showtime='2031-02-03', tickets=2,
                    seat_mode='middle', spot_preferred='6排3號,6排1號', **kwargs)


HOME = '''<select id="selectDate"><option value="2031-02-03">2/3</option></select>
<button id="dateSelect" onclick="document.querySelector('#movies').hidden=false">查詢</button>
<div id="movies" hidden><div>測試片<div class="movie_times">
<div class="room">測試廳</div><a href="#" onclick="SetCorp('2031/02/03 10:30:00_changed_opaque')">10:30</a>
</div></div></div><script>function SetCorp(x){location.href='/Booking/Buy01_Seat'}</script>'''

LOGIN = '''<form method="post" action="/Member/Login">
<input name="MemberId" placeholder="會員帳號">
<input name="Password" type="password" placeholder="密碼">
<input type="hidden" name="__RequestVerificationToken" value="fixture-token">
<button type="submit">登入帳號</button><input type="hidden" name="Msg" value="">
</form>'''


def order(seats=False, wrong=False):
    rows = [('影城', '光點華山電影館 測試廳'), ('影片', '測試片'), ('場次時間', '2031/02/03 10:30:00')]
    if seats:
        rows += [('座位資訊', '06排03號,06排01號'), ('票種名稱', ('錯票' if wrong else '早優票')+' ． NT$200 元 X 2張 加服務費20元 X 2')]
    return '<table>'+''.join(f'<tr><td>{k}：</td><td>{v}</td></tr>' for k,v in rows)+'</table>'


def seat_page():
    ticket = '<div><div class="tikcet_type">早優票 NT$200 元</div></div><div><select id="dynamic-ticket" title="newcode" onchange="void(0)">'
    ticket += ''.join(f'<option value="{n}">{n}</option>' for n in range(7))+'</select></div>'
    seats = '<div id="seat"><div class="seat_box">'
    for row in (7, 6, 5):
        seats += f'<ul class="seat_column"><li class="no">{row}排</li>'
        for i, number in enumerate((5,3,1,2,4)):
            seats += f'<li class="seat" id="dynamic-{row}-{number}" onclick="this.classList.toggle(\'select\')">{number}</li>'
        seats += '</ul>'
    return order()+ticket+seats+'</div>銀幕</div><a id="GoNext" href="/Booking/Buy02_ShoppingCar">下一步</a>'


class SpotSettingsTests(unittest.TestCase):
    def test_login_launch_and_ticket_choices(self):
        self.assertIn('全票', SPOT_TICKETS)
        self.assertIn('優待票', SPOT_TICKETS)
        worker = MagicMock()
        worker.settings = settings()
        worker.stop_event.is_set.return_value = True
        with patch('edge_session.desktop_edge') as launch, patch('playwright.sync_api.sync_playwright'):
            run_worker(worker)
        self.assertEqual(launch.call_args.args[1], SPOT_LOGIN_URL)

    def test_validation_and_roundtrip(self):
        value = settings()
        value.validate()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'settings.json'
            save_settings(value, path)
            self.assertEqual(load_settings(path), value)
        self.assertEqual(preferred_seats('06排03號，6-1'), [(6,3),(6,1)])
        for key, bad in [('tickets',7), ('spot_preferred','N7'), ('spot_ticket_name',''), ('eslite_time','25:00')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                value = settings()
                setattr(value,key,bad)
                value.validate()

    def test_fallback_only_if_absent(self):
        def row(name, enabled=True):
            return dict(name=name, id=name, enabled=enabled, options=['0','2'], value='0')
        value = settings(spot_fallback_name='備用票')
        primary, backup = row('早優票'), row('備用票')
        self.assertIs(choose_ticket([primary,backup],value),primary)
        self.assertIs(choose_ticket([backup],value),backup)
        for rows in ([primary, primary, backup], [row('早優票',False),backup], []):
            with self.assertRaises(ValueError):
                choose_ticket(rows,value)

    def test_ui_switch_preserves_settings(self):
        from app import App
        with patch('app.load_settings', return_value=settings()):
            app = App()
        try:
            self.assertEqual(app.ticket_combo.get(),'早優票')
            self.assertIn('全票', app.ticket_combo['values'])
            self.assertIn('優待票', app.fallback_ticket_combo['values'])
            app.variables['spot_fallback_name'].set('備用票')
            app.booking_site.set('威秀')
            app.update_booking_site()
            self.assertEqual(str(app.ticket_combo['state']),'readonly')
            app.booking_site.set('光點華山')
            app.update_booking_site()
            self.assertEqual(app.fallback_ticket_combo.get(),'備用票')
            app.busy(True)
            self.assertEqual(str(app.ticket_combo['state']),'disabled')
            app.busy(False)
            self.assertEqual(str(app.ticket_combo['state']),'normal')
            app.geometry('720x800')
            app.update()
            self.assertLessEqual(app.start_button.winfo_rooty()+app.start_button.winfo_height(),app.winfo_rooty()+app.winfo_height())
        finally:
            if app.after_id:
                app.after_cancel(app.after_id)
            app.destroy()


class SpotBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(channel='msedge', headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.requests = []
        self.wrong = False
        self.home_html = HOME
        self.login_posts = []
        self.login_ok = True
        self.authenticated = False
        def serve(route):
            self.requests.append(route.request.url)
            body = self.home_html
            if '/Member/Login' in route.request.url:
                body = LOGIN
                if route.request.method == 'POST':
                    self.login_posts.append(route.request.post_data)
                    if self.login_ok:
                        self.authenticated = True
                        route.fulfill(status=302, headers={'Location':'/Member/Index'})
                        return
                    body = LOGIN.replace('name="Msg" value=""', 'name="Msg" value="測試登入錯誤"')
            if self.authenticated:
                body = '<a href="/Member/Logout">登出</a>'+body
            if 'Buy01_Seat' in route.request.url:
                body = seat_page()
            if 'Buy02_ShoppingCar' in route.request.url:
                body = order(True,self.wrong)+'<input id="ReadAgree" type="checkbox"><a href="/Booking/Buy03_HoldSeat">前往付款</a>'
            route.fulfill(body='<meta charset="utf-8">'+body,content_type='text/html')
        self.context.route('**/*',serve)
        self.page.goto(SPOT_URL)
        self.events = []
        self.flow = SpotFlow(settings(), lambda *x:self.events.append(x),threading.Event())

    def tearDown(self):
        self.context.close()

    def run_flow(self):
        for _ in range(100):
            self.flow.tick([self.page])
            if not self.flow.active:
                break
            self.page.wait_for_timeout(50)

    def test_login_then_movie_tickets_seats_next(self):
        from urllib.parse import parse_qs
        self.flow.settings.login_email = 'fixture@example.com'
        self.flow.settings.login_password = ' secret! '
        self.page.goto(SPOT_LOGIN_URL)
        self.run_flow()
        self.assertEqual(len(self.login_posts), 1)
        posted = parse_qs(self.login_posts[0])
        self.assertEqual(posted['Password'], [' secret! '])
        self.assertEqual(posted['__RequestVerificationToken'], ['fixture-token'])
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events), self.events)
        self.assertNotIn('secret!', str(self.events))
        self.assertFalse(any('Buy03' in u for u in self.requests))

    def test_failed_login_never_resubmits(self):
        self.login_ok = False
        self.flow.settings.login_email = 'fixture@example.com'
        self.flow.settings.login_password = 'test-pass'
        self.page.goto(SPOT_LOGIN_URL)
        self.run_flow()
        self.assertFalse(self.flow.active)
        self.flow.arm()
        self.run_flow()
        self.assertEqual(len(self.login_posts), 1)
        self.assertFalse(any('Buy01' in u for u in self.requests))

    def test_login_missing_credentials_waits_for_manual_login(self):
        self.page.goto(SPOT_LOGIN_URL)
        self.flow.tick([self.page])
        self.assertTrue(self.flow.active)
        self.assertEqual(self.login_posts, [])
        self.authenticated = True
        self.page.goto(SPOT_URL+'Member/Index')
        self.run_flow()
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events), self.events)

    def test_existing_login_session_skips_resubmission(self):
        self.authenticated = True
        self.page.goto(SPOT_URL+'Member/Index')
        self.run_flow()
        self.assertEqual(self.login_posts, [])
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events), self.events)

    def test_new_ticket_names_use_live_prices_and_quantities(self):
        for primary, backup, expected in [('全票', '優待票', '全票'), ('未開放票種', '優待票', '優待票')]:
            with self.subTest(primary=primary):
                value = settings(spot_ticket_name=primary, spot_fallback_name=backup)
                rows = [dict(id='changing-'+name, name=name+' NT$999 元', enabled=True,
                             options=['0','2'], value='0') for name in ('全票','優待票')]
                self.assertEqual(choose_ticket(rows, value)['id'], 'changing-'+expected)

    def test_browser_error_page_recovery_is_limited_to_movie_search(self):
        page = MagicMock()
        page.url = 'chrome-error://chromewebdata/'
        page.is_closed.return_value = False
        self.flow.page = page
        self.flow.search_failed = True
        self.flow.retry_at = 0
        self.flow.tick([page])
        page.goto.assert_called_once_with(SPOT_URL, wait_until='domcontentloaded', timeout=10000)
        page.goto.reset_mock()
        self.flow.stage = 'seat'
        self.flow.retry_at = 0
        self.flow.tick([page])
        page.goto.assert_not_called()

    def test_login_rejects_external_form_without_filling(self):
        self.page.goto(SPOT_LOGIN_URL)
        self.flow.settings.login_email = 'fixture@example.com'
        self.flow.settings.login_password = 'test-pass'
        self.page.locator('form').evaluate("el=>el.action='https://example.com/Member/Login'")
        self.flow.tick([self.page])
        self.assertFalse(self.flow.active)
        self.assertEqual(self.page.get_by_placeholder('密碼', exact=True).input_value(), '')
        self.assertEqual(self.login_posts, [])

    def test_login_error_does_not_leak_credentials(self):
        from playwright.sync_api import Locator
        self.page.goto(SPOT_LOGIN_URL)
        self.flow.settings.login_email = 'fixture@example.com'
        self.flow.settings.login_password = 'secret-value'
        with patch.object(Locator, 'fill', side_effect=BrowserError('secret-value fixture@example.com')):
            self.flow.tick([self.page])
        self.assertNotIn('secret-value', str(self.events))
        self.assertNotIn('fixture@example.com', str(self.events))
        self.assertFalse(self.flow.active)

    def test_login_redirect_dom_replacement_waits_without_resubmitting(self):
        from playwright.sync_api import Locator
        self.flow.login_pending = True
        self.flow.login_attempted = True
        self.authenticated = True
        self.page.goto(SPOT_URL+'Member/Index')
        with patch.object(Locator, 'evaluate_all', side_effect=BrowserError('Execution context was destroyed')):
            self.flow.tick([self.page])
        self.assertTrue(self.flow.active)
        self.run_flow()
        self.assertEqual(self.login_posts, [])
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events), self.events)

    def test_movie_retries_every_30_seconds_then_continues(self):
        self.home_html = HOME.replace('測試片', '其他片')
        self.page.goto(SPOT_URL)
        with patch('spot.time.monotonic', return_value=100) as now:
            self.flow.arm()
            self.flow.tick([self.page])
            self.flow.tick([self.page])
            initial = len(self.requests)
            now.return_value = 129.9
            self.flow.tick([self.page])
            self.assertEqual(len(self.requests), initial)
            now.return_value = 130
            self.flow.tick([self.page])
            self.assertEqual(len(self.requests), initial+1)
            self.flow.tick([self.page])
            now.return_value = 159.9
            self.flow.tick([self.page])
            self.assertEqual(len(self.requests), initial+1)
            self.home_html = HOME
            now.return_value = 160
            self.flow.tick([self.page])
            self.run_flow()
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events),self.events)
        self.assertFalse(any('Buy03' in u for u in self.requests))

    def test_missing_date_and_server_error_retry_without_fast_loop(self):
        self.page.set_content('<p>Service unavailable</p>')
        with patch('spot.time.monotonic', return_value=100) as now:
            self.flow.arm()
            self.flow.tick([self.page])
            now.return_value = 130
            with patch.object(self.page, 'reload', side_effect=BrowserError('server unavailable')) as reload:
                self.flow.tick([self.page])
                now.return_value = 159
                self.flow.tick([self.page])
                self.assertEqual(reload.call_count, 1)
            self.home_html = HOME.replace('2031-02-03', '2031-02-04')
            now.return_value = 160
            self.flow.tick([self.page])
            self.flow.tick([self.page])
            self.assertTrue(self.flow.active)
            self.home_html = HOME
            now.return_value = 190
            self.flow.tick([self.page])
            self.run_flow()
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events),self.events)

    def test_stop_prevents_scheduled_refresh(self):
        self.page.set_content('<p>No movies yet</p>')
        self.flow.retry_at = 0
        self.flow.stop.set()
        with patch.object(self.page, 'reload') as reload:
            self.flow.tick([self.page])
        reload.assert_not_called()

    def test_end_to_end_stops_before_payment_even_with_agree(self):
        self.flow.settings.agree = True
        self.run_flow()
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events),self.events)
        self.assertFalse(self.page.locator('#ReadAgree').is_checked())
        self.flow.arm()
        self.flow.tick([self.page])
        self.assertEqual(sum('Buy02_ShoppingCar' in u for u in self.requests),1)
        self.assertFalse(any('Buy03' in u for u in self.requests))

    def test_wrong_confirmation_stops(self):
        self.wrong = True
        self.run_flow()
        self.assertTrue(any('不符' in e[1] for e in self.events),self.events)
        self.assertFalse(any('Buy03' in u for u in self.requests))

    def test_fallback_reaches_confirmation(self):
        self.flow.settings.spot_ticket_name = '不存在票種'
        self.flow.settings.spot_fallback_name = '早優票'
        self.run_flow()
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events),self.events)
        self.assertFalse(any('Buy03' in u for u in self.requests))

    def test_manual_seats_wait_then_continue(self):
        self.flow.settings.seat_mode = 'manual'
        for _ in range(6):
            self.flow.tick([self.page])
        self.assertFalse(self.flow.submitted)
        self.page.locator('#dynamic-6-3').click()
        self.page.locator('#dynamic-6-1').click()
        self.run_flow()
        self.assertTrue(any('已到確認付款入口' in e[1] for e in self.events),self.events)

    def test_numbered_rows_odd_even_adjacency_and_closed_seats(self):
        self.page.set_content(seat_page())
        seats = self.page.locator('#seat').evaluate(READ_SEATS)
        plan = seat_plan(seats, settings())
        self.assertEqual({s['id'] for s in plan},{'dynamic-6-3','dynamic-6-1'})
        self.assertLess(next(s['y'] for s in seats if s['row']=='5'),next(s['y'] for s in seats if s['row']=='7'))
        self.page.locator('#dynamic-6-3').evaluate("el=>el.classList.add('close')")
        seats = self.page.locator('#seat').evaluate(READ_SEATS)
        self.assertFalse(next(s for s in seats if s['id']=='dynamic-6-3')['available'])

    def test_cancel_and_foreign_cart_do_not_act(self):
        self.flow.stop.set()
        self.flow.tick([self.page])
        self.assertFalse(self.flow.date_queried)
        self.flow.stop.clear()
        self.page.goto(SPOT_URL+'Booking/Buy02_ShoppingCar')
        self.flow.tick([self.page])
        self.assertFalse(self.flow.active)
        self.assertFalse(any('Buy03' in u for u in self.requests))

    def test_duplicate_movie_does_not_pick_arbitrarily(self):
        self.page.locator('#movies > div').evaluate('el=>el.after(el.cloneNode(true))')
        self.run_flow()
        self.assertTrue(any('多部電影' in e[1] for e in self.events),self.events)
        self.assertFalse(any('Buy01' in u for u in self.requests))


if __name__ == '__main__':
    unittest.main()
