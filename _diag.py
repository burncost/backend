import sys
import time
import types

LOG = open("_diag.log", "w", encoding="utf-8")


def say(msg):
    LOG.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    LOG.flush()


say("start")
for name in ("pymongo", "pymongo.errors", "motor", "motor.motor_asyncio"):
    sys.modules[name] = types.ModuleType(name)


class _Stub:
    pass


_ma = sys.modules["motor.motor_asyncio"]
_ma.AsyncIOMotorClient = _Stub
_ma.AsyncIOMotorDatabase = _Stub
_ma.AsyncIOMotorCollection = _Stub
say("stubs ready")

import sqlalchemy  # noqa: E402

say("sqlalchemy ok")
import sqlalchemy.ext.asyncio  # noqa: E402

say("sqlalchemy.ext.asyncio ok")
from app.config import settings  # noqa: E402

say(f"config ok {settings.DATABASE_URL[:18]}")
import app.core.database  # noqa: E402

say("database ok")
import app.models.category  # noqa: E402

say("category model ok")
from app.services import pricing_service  # noqa: E402

say("pricing ok")
say(str(pricing_service.margin_multiplier()))
say("done")
