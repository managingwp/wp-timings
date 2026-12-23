# wp-timings

See why WordPress requests are slow, without an APM.

- `plugin/wpt-request-timing.php`: an mu-plugin that writes one JSON line per slow request.
- `report/wp_timing_report.py`: turns that log into a single-file HTML dashboard with findings and suggested fixes.

## What gets logged

Total time, URI, method, status, request type (front, ajax, cron, rest, admin), query count, peak memory, object cache hits and misses, Redis calls and time, and OPcache health (slow requests only).

`db_ms` and `php_ms` stay empty for now. They need a `db.php` drop-in that times queries, which isn't in this repo yet. CPU time isn't logged yet either.

## Install

1. Copy `plugin/wpt-request-timing.php` to `wp-content/mu-plugins/`.
2. Make sure the site's PHP user can write to the log folder. The default log is `logs/wp-timing.log`, one level above the WordPress root. On GridPane that is `/var/www/<domain>/logs/wp-timing.log`.

Optional constants:

| Constant | Default | Purpose |
| --- | --- | --- |
| `WPT_TIMING_MIN` | `0.5` | Log requests that take at least this many seconds |
| `WPT_TIMING_SAMPLE` | `0` | Share of faster requests to log too, from 0 to 1 |
| `WPT_TIMING_LOG` | see above | Full path to the log file |

Keep the log outside the webroot. It stores full request URIs, including query strings, which can hold personal data or tokens. Check a log, or a report built from it, before you share it.

## Build a report

Needs Python 3.8+, no other packages.

```bash
./report/wp_timing_report.py wp-timing.log -t "example.com"   # writes wp-timing-report.html
./report/wp_timing_report.py a.log b.log.gz -o report.html    # several files
./report/wp_timing_report.py wp-timing.log --text             # console summary
./report/wp_timing_report.py wp-timing.log --since 2026-01-01T12:00 --until 2026-01-01T13:00
```

## Rotate the log

`/etc/logrotate.d/wp-timing`:

```txt
/var/www/*/logs/wp-timing.log {
    size 10M
    rotate 5
    missingok
    notifempty
    compress
    copytruncate
}
```

## Good to know

- Requests served from a page cache never reach PHP, so they aren't logged.
- Time spent waiting for a free PHP worker isn't counted. Compare with the web server's request time.

## Support

If this helps you, you can [support the project](https://managingwp.io/support-coffee/).

## License

MIT
