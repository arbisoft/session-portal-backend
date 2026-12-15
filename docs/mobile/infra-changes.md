# Mobile backend cutover

**Release blocked** pending the [paired session-portal-internal change](session-portal-internal-be-0.md) for BE-0.7, BE-0.10 and BE-0.13. Keep BE-0 open until that change merges and its acceptance checks pass.

Apply in the infrastructure repository through its normal review process. These excerpts cover authentication, downloads, engagement and playback. Production A remains VPN-only. Review runs on a separate registrable domain, VM, network and data plane, with no production credentials or VPN routes. Never enable a public staff include based on this document. Review has synthetic review_only rows only, no production data imports, Google, web frontend, staff login or remote notification providers.

## Google binding gate

Run on the staff service only. Import the restricted provider history with `python manage.py seed_google_identities verified.csv` (columns `user_id,email,sub,verified`, with `true` for verified rows). Import skips automatic links with contradictory history, unverified evidence or a recorded last login over 90 days ago. A missing login date is unknown. Staff follow the same rules. Legacy web sign-in still binds an unclaimed matching account after Google authentication. A linked subject cannot be transferred by this process.

Run `python manage.py reconcile_google_identities` on a private console to inspect pending evidence. Verify the account, current email and Google subject independently before running `python manage.py reconcile_google_identities --release REVIEW_ID --operator OPERATOR_ID --reason TICKET_REFERENCE`. The decision and timestamp are stored with the evidence. Correct conflicting account ownership before retrying.

Require `python manage.py reconcile_google_identities --check` to exit zero before staff cutover. Stop deployment on failure. The check covers active accounts with a login or outstanding token issued in the last 90 days and evidence of Google use. Evidence includes an imported link review or a generated username (legacy `email_subject` or current `google_` followed by 32 hexadecimal characters). A password login or token alone does not establish Google use. Import provider history first so that accounts with custom usernames are covered.

## Runtime

Use these Ansible variables for the backend service, workers and single scheduler. Set the trusted address to the actual nginx peer seen by gunicorn. Block direct access to gunicorn except from nginx and the VPN-only server BFF. For loopback Redis the containers use host networking. Otherwise use the private service name in both URLs. Use a dedicated Django key, Fernet key, and a separate ordered pair of at least 32-byte random media keys per environment. Supply the current key first. Remove the previous key only after 24 hours. Keep all secrets in the vault and run secret-bearing tasks with no_log.

```yaml
asp_environment:
  DJANGO_DEBUG: "false"
  DJANGO_ALLOWED_HOSTS: "{{ asp_hostname }}"
  DJANGO_SECRET_KEY: "{{ vault_asp_django_key }}"
  DB_NAME: "{{ asp_db_name }}"
  REDIS_CACHE_URL: redis://127.0.0.1:6379/1
  CELERY_BROKER_URL: redis://127.0.0.1:6379/0
  CELERY_RESULT_BACKEND: redis://127.0.0.1:6379/0
  RESUMABLE_UPLOAD_ROOT: /app/arbisoft_sessions_portal/uploads_tmp
  PUBLIC_API_ORIGIN: "https://{{ asp_hostname }}"
  REVIEW_ENVIRONMENT: "{{ '1' if asp_review else '0' }}"
  PUSH_DELIVERY_ENABLED: "0"
  GOOGLE_OAUTH_CLIENT_IDS: "{{ '' if asp_review else asp_google_client_ids | join(',') }}"
  ALLOWED_GOOGLE_HD: arbisoft.com,edly.io
  VPN_CIDRS: "{{ '' if asp_review else asp_vpn_cidrs | join(',') }}"
  TRUSTED_PROXY_IPS: "{{ asp_nginx_peer }}"
  MOBILE_REPLAY_KEY: "{{ vault_asp_fernet_key }}"
  MEDIA_GRANT_KEYS: "{{ asp_current_kid }}:{{ vault_asp_current_key }},{{ asp_previous_kid }}:{{ vault_asp_previous_key }}"
  EVENT_WRITES_FROZEN: "{{ '1' if asp_slug_freeze else '0' }}"
  MEDIA_SERVE_MODE: "{{ 'xaccel' if asp_accelerate else 'django' }}"
  PROTECTED_MEDIA: "{{ '1' if asp_review or asp_phase_2b else '0' }}"
  GUNICORN_CMD_ARGS: "--access-logfile - --access-logformat '%(m)s %(s)s %(D)s'"
```

Set ALLOWED_HOSTS to the exact hostnames in the deployment settings. The local override must keep the base logging filters, cache, middleware, beat schedule and DRF settings. With debug off, DJANGO_ALLOWED_HOSTS enables Secure Django session and CSRF cookies, a five-minute HSTS policy and SECURE_PROXY_SSL_HEADER. Restrict gunicorn to trusted upstreams that overwrite X-Forwarded-Proto. Keep the web access and __Host-access cookie transition in the frontend. Run these Compose services using the existing backend image and the same environment and mounts as web. Render the environment as a YAML mapping using Ansible to_nice_yaml before deployment.

```yaml
x-backend: &backend
  image: "{{ asp_backend_image }}"
  restart: unless-stopped
  network_mode: host
  environment:
{{ asp_environment | to_nice_yaml(indent=2) | indent(4, true) }}
  volumes: &backend_mounts
    - "{{ ASPB_HOST_MEDIA_ROOT }}:/app/arbisoft_sessions_portal/media"
    - "{{ asp_upload_root }}:/app/arbisoft_sessions_portal/uploads_tmp"
    - "{{ asp_beat_root }}:/var/lib/celery"
services:
  celery-beat:
    <<: *backend
    entrypoint: [celery, -A, arbisoft_sessions_portal, beat, -l, info, --schedule, /var/lib/celery/beat-schedule]
    deploy:
      replicas: 1
  media:
    <<: *backend
    entrypoint: [nice, -n, "10", ionice, -c3, celery, -A, arbisoft_sessions_portal, worker, -Q, media, --concurrency=1, --prefetch-multiplier=1, -O, fair, -l, info]
  push:
    <<: *backend
    entrypoint: [celery, -A, arbisoft_sessions_portal, worker, -Q, push, -l, info]
```

Set the same `VIDEO_TRANSCODE_TIMEOUT_SECONDS` on every worker sharing the Redis broker. The broker visibility timeout covers the source decode and two encode/decode pairs plus one hour of grace, 26 hours by default. A lost worker connection can delay redelivery for that long.

Keep the default celery queue worker for the heartbeat, cleanup and ordinary jobs. Pre-create writable volume directories and verify the rendered environment inside each container. The VPN probe GET /api/v1/health/ checks Postgres, cache and broker. Alert on a 503 or beat=false for three minutes. Check one scheduler process and the expiry of the beat:heartbeat cache key. Do not provision APNs or FCM secrets on review.

Restart the media worker with the flags above and roll out the new task routes to all producers. Redis serves uploads and posters at priority 0 before rendition and HLS jobs at 9. One running encode can finish first. Monitor both Redis lists (`media` and `media\x06\x169` with the default Kombu separator). Alert if interactive work remains queued after the running job finishes, or if the oldest waiting upload exceeds the transcode timeout. Check worker health and prefetch before adding capacity.

## nginx

Mount the media volume read-only at the same absolute ASPB_HOST_MEDIA_ROOT path inside nginx. Bind /run/nginx-error:/run/nginx-error in the nginx container volumes. Start the restricted Unix datagram sink before nginx. Keep this http-context configuration in the generated include. The external manifest includes the review routes below. Expand it with each subsequent approved release. Do not use a broad /api/v1/ allow rule.

```nginx
map $request_uri $route_id {
    default other;
    ~^/api/v1/app-config/([?]|$) config;
    ~^/api/v1/users/login/email/mobile/([?]|$) review_login;
    ~^/api/v1/users/login/google-id-token/([?]|$) google_login;
    ~^/api/v1/users/token/refresh/([?]|$) refresh;
    ~^/api/v1/users/reattest/([?]|$) reattest;
    ~^/api/v1/users/logout/([?]|$) logout;
    ~^/api/v1/users/logout/revoke/([?]|$) revoke;
    ~^/api/v1/users/me/([?]|$) profile;
    ~^/api/v1/me/progress/([?]|$) progress;
    ~^/api/v1/me/progress/batch/([?]|$) progress_batch;
    ~^/api/v1/me/progress/[0-9]+/([?]|$) progress_update;
    ~^/api/v1/me/devices/([?]|$) devices;
    ~^/api/v1/me/devices/[-a-f0-9]+/([?]|$) registration;
    ~^/api/v1/me/devices/[-a-f0-9]+/push/([?]|$) withdraw;
    ~^/api/v1/me/devices/([-a-f0-9]+/revoke|revoke-others)/([?]|$) remote_logout;
    ~^/api/v1/me/follows/([?]|$) follows;
    ~^/api/v1/me/follows/(tag|playlist|presenter)/[0-9]+/([?]|$) follow;
    ~^/api/v1/me/notifications/([-a-f0-9]+/)?([?]|$) inbox;
    ~^/api/v1/me/notifications/read/([?]|$) mark_read;
    ~^/api/v1/me/notification-settings/([?]|$) preferences;
    ~^/api/v1/events/all/([?]|$) events;
    ~^/api/v1/events/tags/([?]|$) tags;
    ~^/api/v1/events/playlists/([?]|$) playlists;
    ~^/api/v1/events/recommendations/[-A-Za-z0-9_]+/([?]|$) recommendations;
    ~^/api/v1/events/videoasset/[-A-Za-z0-9_]+/([?]|$) detail;
    ~^/api/v1/events/videoasset/[-A-Za-z0-9_]+/view/([?]|$) view;
    ~^/api/v1/events/videoasset/[-A-Za-z0-9_]+/playback/([?]|$) playback;
    ~^/api/v1/events/videoasset/[-A-Za-z0-9_]+/hls/(master[.]m3u8|v/[0-9]+[.]m3u8|s/[0-9]+/(init[.]mp4|[0-9]+[.]m4s)|sub/en[.]m3u8|sub/en/[0-9]+[.]vtt)([?]|$) hls;
    ~^/api/v1/events/videoasset/[-A-Za-z0-9_]+/stream/([?]|$) stream;
    ~^/api/v1/events/videoasset/[-A-Za-z0-9_]+/download-options/([?]|$) download_options;
    ~^/api/v1/me/downloads/([?]|$) download_issue;
    ~^/api/v1/me/downloads/validate/([?]|$) download_validate;
    "~^/api/v1/me/downloads/by-transfer/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/([?]|$)" download_abort;
    "~^/api/v1/me/downloads/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/([?]|$)" download_delete;
    "~^/api/v1/me/downloads/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/renew-url/([?]|$)" download_renew;
    "~^/api/v1/me/downloads/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/file/([?]|$)" download_file;
    ~^/api/v1/events/videoasset/[-A-Za-z0-9_]+/captions/en[.]vtt([?]|$) caption;
    ~^/api/v1/events/videoasset/[-A-Za-z0-9_]+/thumbnail/(320|640|1280)[.](webp|jpg)([?]|$) thumbnail;
}
map "$request_method:$route_id" $review_ok {
    default 0;
    ~^GET:(config|profile|events|tags|playlists|recommendations|detail|playback|download_options|progress)$ 1;
    ~^POST:(review_login|refresh|logout|revoke|view|download_issue|download_validate|download_renew|progress_batch|remote_logout|mark_read)$ 1;
    ~^DELETE:(download_delete|download_abort|withdraw)$ 1;
    ~^(GET|HEAD|OPTIONS):(stream|caption|thumbnail|download_file|hls)$ 1;
    ~^PUT:(registration|follow|progress_update)$ 1;
    ~^GET:(devices|registration|follows|inbox|preferences)$ 1;
    ~^PATCH:preferences$ 1;
}
map $request_uri $unsafe_path {
    default 0;
    ~*^[^?]*(%2f|%5c|%2e|%25|//|/[.][.]?(/|[?]|$)) 1;
}
map $upstream_http_x_accel_redirect $accelerated { default 1; "" 0; }
log_format safe '$request_id $request_method $route_id $status $upstream_status $upstream_response_time $accelerated $body_bytes_sent $request_time';
access_log /var/log/nginx/access.log safe;
error_log syslog:server=unix:/run/nginx-error/error.sock,tag=nginx,nohostname warn;
upstream asp_backend { server 127.0.0.1:8000; }
```

When nginx takes over HSTS, hide the upstream header in the TLS server and start with the same five-minute policy. Increase the lifetime after validating HTTPS across the host. Use the following security_headers.conf. Preserve the approved staff frontend CSP for Next locations with its required script nonces. Apply the restrictive policy below on the API and media.

```nginx
add_header Strict-Transport-Security "max-age=300" always;
add_header Content-Security-Policy "default-src 'none'; frame-ancestors 'none'" always;
add_header X-Frame-Options DENY always;
add_header X-Content-Type-Options nosniff always;
```

Render vpn.conf from the same CIDRs exported as VPN_CIDRS. Keep login throttles in Django so failed passwords can return the precise reviewer lockout interval. Do not use an nginx login zone on the refresh endpoint.

```nginx
{% for cidr in asp_vpn_cidrs %}
allow {{ cidr }};
{% endfor %}
deny all;
```

A rewrite-phase return can bypass access-phase allow directives. On A, enforce VPN at the network boundary too. Proxy preflight to Django so VPN filtering runs first. In the TLS server use the following Jinja block. Keep the existing staff-only Next, BFF, admin, static and schema locations exclusively in the staff branch with vpn.conf in each. Strip the acceleration header there as well. Do not inherit unsafe stderr logs or another access log in the default server.

```nginx
http2 on;
proxy_hide_header Strict-Transport-Security;
include security_headers.conf;
if ($unsafe_path) { return 404; }
{% if not asp_review %}
include vpn.conf;
{% endif %}
location ^~ /api/ {
    client_max_body_size {{ '64k' if asp_review else asp_staff_upload_limit }};
    {% if asp_review %}
    if ($review_ok = 0) { return 404; }
    {% else %}
    include vpn.conf;
    {% endif %}
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Accel-Capable "";
    proxy_pass http://asp_backend;
    location ~ "^/api/v1/(me/downloads/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/file/|events/videoasset/[-A-Za-z0-9_]+/(stream/|hls/[^?]+|captions/en[.]vtt|thumbnail/(320|640|1280)[.](webp|jpg)))$" {
        {% if asp_review %}
        if ($review_ok = 0) { return 404; }
        {% else %}
        include vpn.conf;
        {% endif %}
        error_log /dev/null;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_next_upstream off;
        proxy_cache off;
        gzip off;
        proxy_set_header Accept-Encoding "";
        proxy_set_header X-Accel-Capable 1;
        proxy_pass http://asp_backend;
    }
}
{% for location in ['media', 'media_cors'] %}
location ^~ /_protected/{{ location }}/ {
    internal;
    error_log /dev/null;
    alias {{ ASPB_HOST_MEDIA_ROOT }}/;
    types { video/mp4 mp4; video/iso.segment m4s; text/vtt vtt; image/webp webp; image/jpeg jpg jpeg; image/png png; }
    disable_symlinks on;
    autoindex off;
    sendfile on;
    gzip off;
    max_ranges 1;
    etag on;
    include security_headers.conf;
    add_header Cache-Control "private, no-store" always;
    {% if location == 'media_cors' %}
    add_header Access-Control-Allow-Origin "*" always;
    add_header Access-Control-Expose-Headers "Content-Length, Content-Range, Accept-Ranges" always;
    {% endif %}
}
{% endfor %}
location /_protected/ { return 404; }
{% if not asp_review and not asp_phase_2b %}
location ~ ^/media/captions/(?<cue>[-A-Za-z0-9_]+[.](vtt|srt)|[0-9]+/([0-9a-f]+/)?en[.]vtt)$ {
    include vpn.conf;
    limit_except GET { deny all; }
    alias {{ ASPB_HOST_MEDIA_ROOT }}/captions/$cue;
    types { text/vtt vtt; application/x-subrip srt; }
    autoindex off;
    disable_symlinks on;
    include security_headers.conf;
    add_header Cache-Control "private, no-store" always;
}
location ~ ^/media/thumbnails/(?<poster>[-A-Za-z0-9_]+[.](jpg|jpeg|png|webp))$ {
    include vpn.conf;
    limit_except GET { deny all; }
    alias {{ ASPB_HOST_MEDIA_ROOT }}/thumbnails/$poster;
    autoindex off;
    disable_symlinks on;
    include security_headers.conf;
    add_header Cache-Control "private, no-store" always;
}
{% endif %}
location /media/ { return 404; }
{% if asp_review %}
location / { return 404; }
{% endif %}
```

Do not configure nginx to intercept Django errors. Keep built-in proxy error pages at their default small sizes. Disable custom error documents and redirects for these locations. Test response sizes on 400, 401, 403, 404, 409, 410, 412, 416, 429 and 5xx through every hop. The maximum failed response body is 4096 bytes. Strip no Range or If-Match headers. Preserve duplicate Range values for rejection or reject them at ingress. Never expose internal aliases to direct callers. Keep native Range, If-Range and strong If-Match processing enabled. The response to an invalid validator must be 412 with zero media bytes. For grants verify wildcard CORS without credentials on 200 and 206. OPTIONS must return 204, GET/HEAD/OPTIONS, Range and If-Range, and max-age 86400. Enforce the 16 MiB chunk limit or larger on the VPN upload location. The raw video alias is absent in this Phase 3a example.

Use a separate Vector socket transform with no raw input sink or debug tap. This example retains only an allowlisted level and category. Match the request against the same generated route map if retaining a route label. Drop unknown records and never persist the raw message. Re-test a worker sentinel after each socket rotation.

```toml
[sources.nginx]
type = "socket"
mode = "unix_datagram"
path = "/run/nginx-error/error.sock"
[transforms.sanitized]
type = "remap"
inputs = ["nginx"]
drop_on_abort = true
drop_on_error = true
source = '''
msg = string!(.message)
category = if contains(msg, "upstream") { "upstream" } else if contains(msg, "too large body") { "body_limit" } else if contains(msg, "limiting requests") { "rate_limit" } else if contains(msg, "SSL") || contains(msg, "acme") { "tls" } else { abort }
. = {"level": "warn", "category": category}
'''
[sinks.errors]
type = "file"
inputs = ["sanitized"]
path = "/var/log/nginx/diagnostic.jsonl"
encoding.codec = "json"
```

## Association files for staff

Install both files under /srv/asp-links on the staff server only. Mode A keeps both behind the VPN. Use the custom scheme for app links until a separately approved public deployment. Render these two files using release signing metadata for the host being deployed.

```json
{"applinks":{"details":[{"appIDs":["{{ asp_apple_team_id }}.{{ asp_ios_bundle_id }}"],"components":[{"/":"/videos"},{"/":"/videos/*"},{"/":"/videos/results","?":{"search":"*"}}]}]}}
```

```json
[{"relation":["delegate_permission/common.handle_all_urls"],"target":{"namespace":"android_app","package_name":"{{ asp_android_package }}","sha256_cert_fingerprints":{{ asp_play_signing_fingerprints | to_json }}}}]
```

Use `com.arbisoft.sessions` for the production app identifiers and the staging identifiers and signing certificates on staging. Add the following locations to the staff TLS block.

```nginx
{% if not asp_review %}
{% for name in ['apple-app-site-association', 'assetlinks.json'] %}
location = /.well-known/{{ name }} {
    include vpn.conf;
    if ($request_method != GET) { return 405; }
    types {}
    default_type application/json;
    alias /srv/asp-links/{{ name }};
    disable_symlinks on;
    include security_headers.conf;
}
{% endfor %}
{% endif %}
```

## Rollout checks

1. Inventory historical caption and thumbnail names before tightening the bridge. Ensure every active web build supports the public origin and root-relative paths. Deploy the Phase 1 web reader first. Test a fully loaded pre-cutover tab after seven days, including login in another tab. Hold cutover if build inventory or retirement cannot be verified.
2. Freeze event writes, drain old writers and run migrations. Reconcile the verified, access-controlled user history using `python manage.py seed_google_identities verified.csv`. Run the [Google binding gate](#google-binding-gate) before staff cutover. Verify each event has one matching canonical claim, then unfreeze. Set up reviewer group membership and future profile deadlines only in the synthetic environment.
3. Run `python manage.py audit_media --dry-run` against a migrated snapshot. On release run `python manage.py audit_media`, check every failure and schedule `python manage.py backfill_normalise --batch 3 --sleep 120` off hours. Verify codec and disk inventory before alpha.
4. Start with Django mode and VPN-only thumbnail and caption aliases. Test old and Phase 1 web builds against both nginx and direct server upstream. Check login, cards, search, posters, actual VTT cue rendering, HEAD, seek, If-Range and If-Match. Enable acceleration and remove only the raw video alias after both upstream paths pass. The client must never see a loopback or doubled origin.
5. Follow the [caption cutover](playback.md#caption-cutover). Enable protected poster and caption URLs together after the poster variants and VTT conversions exist. Repeat the matrix before removing the bridge. Roll back to Django serving with the last compatible web build and keep removed aliases closed.
6. Before public review verify the rendered config with nginx -t, method-by-method outside-VPN positive and negative requests, traversal, credentials, HSTS, log sentinel leakage including search, Referer, failures and internal redirects, synthetic-only visibility, rotation and session caps. Require a security review and repeat after rollout or rollback. Review rollback stays isolated. Universal Links association files remain disabled in mode A.

## Engagement workers

Apply migrations before enabling the push worker. Run one beat scheduler and keep the default, media and push queues
consumed. The push queue handles publication, repair and alerts. Best-effort background revocation runs only in production. Monitor the
oldest due delivery, repeated lease expiry, permanent provider failures and queue backlog. A worker crash after
provider acceptance can repeat an OS alert. The inbox item ID and provider collapse key remain stable.

Set `ORIGIN_ID=staff-prod` on production and `ORIGIN_ID=staff-staging` on staging. Delivery requires
`PUSH_DELIVERY_ENABLED=1`. Mount the staff deployment's APNs signing key and Firebase service account from the
secret store at `APNS_KEY_FILE` and `FCM_SERVICE_ACCOUNT_FILE`. Set `APNS_KEY_ID`, `APNS_TEAM_ID` and
`APNS_TOPIC` for the matching signing identity. The API and worker must share `MOBILE_REPLAY_KEY` for encrypted
revoke messages. Review forces the review origin and disables both transports. Keep all provider keys off that host.

Enable the existing `follows` config flag for client rollout. Staff can select a visible event and use
**Send test notification to me** in admin to test a personal inbox and registered device. No other recipient is added.

The minute sweep starts batches for up to 45 seconds and finishes any in-flight batch. Each FCM call carries
up to 500 individually addressed messages. APNs shares an HTTP/2 client across at most 16 concurrent requests
per worker process. The worker rechecks each lease and registration before applying results.

Treat `apns_configuration` and `fcm_configuration` as deployment alerts. Check the topic, bundle, environment,
signing identity and credentials. Reload workers after changing their environment. A configuration failure stops
that sweep. The next sweep picks up outstanding work and retries affected failures after one minute, subject to
the five-attempt limit. No device action is needed. Only APNs `BadDeviceToken` quarantines a destination.
Personal staff tests bypass category choices and still respect permission, quiet hours, visibility and session state.
