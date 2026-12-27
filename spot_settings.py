import re
import unicodedata

SPOT_URL = 'https://spot-hs.tixi.com.tw/'
SPOT_LOGIN_URL = SPOT_URL + 'Member/Login'
SPOT_TICKETS = ('全票', '優待票', '早優票', '光點付費會員or敬老愛心票or年票')


def normalize(text):
    return ' '.join(unicodedata.normalize('NFKC', text).split()).casefold()


def preferred_seats(value):
    result = []
    for token in value.replace('，', ',').split(','):
        if not token.strip():
            continue
        match = re.fullmatch(r'\s*(\d+)\s*(?:排|-)\s*(\d+)\s*號?\s*', token)
        if not match or min(map(int, match.groups())) < 1:
            raise ValueError('光點優先座位請輸入 6排3號,6排1號 或 6-3,6-1。')
        item = tuple(map(int, match.groups()))
        if item not in result:
            result.append(item)
    return result
