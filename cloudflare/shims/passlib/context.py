import bcrypt as _bcrypt


class CryptContext:
    def __init__(self, schemes=None, deprecated=None, bcrypt__rounds=12, **_kwargs):
        if schemes and list(schemes) != ["bcrypt"]:
            raise ValueError("Ban passlib rut gon chi ho tro bcrypt")
        self._rounds = int(bcrypt__rounds or 12)

    @staticmethod
    def _secret(secret):
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        return secret[:72]  # bcrypt chi dung 72 byte dau (giong passlib)

    def hash(self, secret):
        return _bcrypt.hashpw(self._secret(secret), _bcrypt.gensalt(self._rounds)).decode("ascii")

    def verify(self, secret, hashed):
        if not hashed:
            return False
        if isinstance(hashed, str):
            hashed = hashed.encode("ascii")
        try:
            return _bcrypt.checkpw(self._secret(secret), hashed)
        except ValueError:
            return False

    def identify(self, hashed):
        return "bcrypt" if hashed and str(hashed).startswith(("$2a$", "$2b$", "$2y$")) else None

    def needs_update(self, hashed):
        return False
