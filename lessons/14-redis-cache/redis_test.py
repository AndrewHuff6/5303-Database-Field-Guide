# read -rs -p "Redis password: " REDIS_PASSWORD
# export REDIS_PASSWORD
# echo
# bf76d7d3e62d2a5f763093868907130ed9207f764148b414d92130c0c81db5e1

import os
import redis

print(os.environ["REDIS_PASS"])

db = redis.Redis(
    host="165.245.138.189",
    port=6379,
    password=os.environ["REDIS_PASS"],
    db=0,
    decode_responses=True,
    socket_connect_timeout=5,
)

print(db.ping())

db.set("course", "Advanced Database Systems")
db.set("university", "MSU Texas")

print(db.get("course"))
print(db.get("university"))

db.incr("visitors")
print(f"Visitors: {db.get('visitors')}")
