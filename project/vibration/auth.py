import hashlib, hmac, secrets, time


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    return (
        salt
        + ":"
        + hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 310000).hex()
    )


def verify(password, stored):
    return hmac.compare_digest(password_hash(password, stored.split(":")[0]), stored)


class Sessions:
    def __init__(self):
        self.tokens = {}
        self.attempts = {}

    def create(self):
        now = time.time()
        self.tokens = {k: v for k, v in self.tokens.items() if v > now}
        if len(self.tokens) > 100:
            self.tokens.clear()
        token = secrets.token_urlsafe(32)
        self.tokens[token] = now + 86400
        return token

    def valid(self, token):
        return self.tokens.get(token, 0) > time.time()

    def throttle(self, ip):
        now = time.time()
        self.attempts = {k: v for k, v in self.attempts.items() if now - v[0] < 300}
        t, n = self.attempts.get(ip, (now, 0))
        self.attempts[ip] = (t, n + 1)
        return n < 10
