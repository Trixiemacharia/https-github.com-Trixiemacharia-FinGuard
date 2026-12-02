#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKEND_DIR="$PROJECT_ROOT/fintech"
cd "$BACKEND_DIR"

python ../manage.py shell -c "from django.conf import settings; name=settings.DATABASES['default']['NAME'].lower(); assert settings.DEBUG, 'Refusing reset: DEBUG must be True'; assert any(tag in name for tag in ('demo', 'dev')), f'Refusing reset: database name {name!r} is not marked demo/dev'; print('Safe demo database:', name)"
python ../manage.py check --database default
python ../manage.py shell -c "from django.core.cache import cache; cache.set('finguard_demo_preflight', 'ok', 5); assert cache.get('finguard_demo_preflight') == 'ok'; cache.delete('finguard_demo_preflight'); print('Redis reachable')"
curl --fail --silent --show-error http://127.0.0.1:8000/api/v1/health/ >/dev/null
echo "Daphne reachable"
timeout 8 celery -A fintech inspect ping >/dev/null
echo "Celery worker reachable"

# Rate limiting uses Django's cache keys; preserve unrelated cache entries and websocket tickets.
python ../manage.py shell -c "from django.conf import settings; from redis import Redis; client=Redis.from_url(settings.CACHE_REDIS_URL); keys=list(client.scan_iter(match='*throttle*')); deleted=client.delete(*keys) if keys else 0; print(f'Cleared {deleted} Redis rate-limit key(s)')"
python ../manage.py flush --no-input
python ../manage.py migrate --noinput
python ../manage.py seed_demo
echo "Demo credentials: wanjiku@demo.finguard.test / analyst@demo.finguard.test — Demo#1234"
