# Environment And Settings

## Что реально читается из `.env`

При первом запуске проект переносит базовые значения из `.env` в `bot_settings`.

Основные переменные:

- `TELEGRAM_BOT_TOKEN`
- `ADMIN_TELEGRAM_ID`
- `DOMAIN`
- `PANEL_LOGIN`
- `PANEL_PASSWORD`
- `SUPPORT_BOT_TOKEN`
- `TELEGRAM_BOT_USERNAME`
- `YOOKASSA_SHOP_ID`
- `YOOKASSA_SECRET_KEY`
- `YOOKASSA_ENABLED`
- `CRYPTOBOT_ENABLED`
- `CRYPTOBOT_TOKEN`
- `CRYPTOBOT_WEBHOOK_SECRET`
- `DB_PATH`
- `FLASK_SECRET_KEY`
- `ADMIN_IP_ALLOWLIST`
- `TRUSTED_PROXY_CIDRS`
- `ENABLE_WEB_UPDATES`

`DB_PATH` влияет напрямую на путь к SQLite. Остальные значения в основном копируются в `bot_settings` и дальше редактируются уже через админку.

`ADMIN_TELEGRAM_ID` принимает один ID или несколько положительных числовых Telegram ID через запятую, например `123456789,987654321`. Каждый указанный пользователь получает административное меню и право обрабатывать администраторские действия; уведомления отправляются всем указанным администраторам.

`ENABLE_WEB_UPDATES` сохранён для совместимости конфигурации. Встроенная
проверка наличия обновлений работает, но изменение живых исходников через git/pip
не выполняется даже при включённом флаге. Production обновляется проверенным
образом после backup с возможностью возврата к предыдущему образу без отката БД.

`FLASK_SECRET_KEY` используется для подписи Flask-сессий админки. Он должен быть случайным и длинным: минимум 32 символа, лучше 64 hex-символа. Известные placeholder-значения из шаблона считаются небезопасными; при их обнаружении приложение использует сохранённый сильный ключ из БД или генерирует новый.

`ADMIN_IP_ALLOWLIST` — список доверенных IP/CIDR через пробел, запятую или перенос строки. Эти адреса не попадают под внутренний лимит неверных входов в админку и лимит неверных `/sub/` или `/happ/` токенов. Настройка не отменяет пароль админки и не заменяет системный Fail2Ban.

`TRUSTED_PROXY_CIDRS` — адреса только непосредственных reverse proxy. Заголовок
`X-Forwarded-For` игнорируется от остальных клиентов. По умолчанию доверены
localhost и Docker bridge (`127.0.0.0/8`, `::1/128`, `172.16.0.0/12`); внешний
CDN или дополнительный proxy нужно добавить явно.

## Важные настройки в `bot_settings`

### Базовые

- `panel_login`
- `panel_password`
- `admin_ip_allowlist`
- `telegram_bot_token`
- `support_bot_token`
- `telegram_bot_username` — username основного бота; используется в том числе
  для Telegram-ссылок `Support-Url` и `Profile-Web-Page-Url` в карточке Happ
- `admin_telegram_id`
- `support_group_id`
- `domain`
- `flask_secret_key`

### Контент и ссылки

- `about_text`
- `support_text`
- `support_user` — URL поддержки для кнопок внутри Telegram-бота; карточка Happ
  всегда ведёт в основной бот из `telegram_bot_username`
- `channel_url`
- `terms_url`
- `privacy_url`
- `subscription_name`

### Trial и рефералка

- `trial_enabled`
- `trial_duration_days`
- `trial_duration_value`
- `trial_duration_unit`
- `enable_referrals`
- `referral_percentage`
- `referral_discount`
- `minimum_withdrawal`

### Оплаты

- `yookassa_enabled`
- `yookassa_shop_id`
- `yookassa_secret_key`
- `sbp_enabled`
- `receipt_email`
- `cryptobot_enabled`
- `cryptobot_token`
- `cryptobot_webhook_secret`
- `p2p_enabled`
- `p2p_card_number`
- `stars_enabled`
- `stars_rub_per_star`
- `email_prompt_enabled`

### Подписки и sync

- `subscription_live_sync`
- `subscription_live_stats`
- `subscription_allow_fallback_host_fetch`
- `subscription_auto_provision` (зарезервирована; текущие пути provisioning её не учитывают)
- `subscription_update_interval_hours` — автообновление подписки Happ: `1`, `3`, `6`, `12` или `24` часа
- `subscription_announce` — информационная строка под сроком подписки в Happ; передаётся как Base64 UTF-8
- `auto_selector_enabled` — добавлять первым сервером `⚡ Автовыбор`
- `ip_limit_enabled` — включить фоновый контроль IP и отложенное ограничение 3x-ui
- `ip_limit_max_ips` — разрешённое количество одновременно наблюдаемых IP на одну VPN-конфигурацию; по умолчанию `10`
- `ip_limit_warning_grace_hours` — время между Telegram-предупреждением и включением нативного лимита 3x-ui; по умолчанию `24`
- `ip_limit_activity_window_minutes` — окно свежей IP-активности, учитываемой мониторингом; по умолчанию `10`
- `auto_selector_max_cpu_percent` — исключать из автовыбора хосты с CPU на уровне порога или выше
- `auto_selector_max_memory_percent` — исключать из автовыбора хосты с RAM на уровне порога или выше
- `auto_selector_health_max_age_seconds` — максимальный возраст успешной проверки хоста; по умолчанию 900 секунд
- `auto_selector_preferred_host` — необязательное точное имя хоста для временного ограничения автовыбора при инциденте. Пустое значение возвращает обычное распределение. Проверки доступности, свежести и нагрузки сохраняются; если выбранный хост отсутствует в подписке или не проходит проверки, виртуальный профиль не добавляется. Ручные профили сохраняются. Настройка хранится в `bot_settings`.
- `happ_routing_enabled`
- `happ_routing_rules`
- `provision_timeout_seconds`
- `panel_sync_enabled`
- `xtls_sync_enabled`
- `enable_global_plans`

## Практический смысл

- `.env` нужен для первого старта и аварийного восстановления.
- `.env` содержит токены и пароли, поэтому файл должен иметь права `600`. `install.sh` скрывает ввод Telegram bot token и выставляет `chmod 600` при генерации.
- Для запуска основного бота нужны `telegram_bot_token` и `admin_telegram_id`; `telegram_bot_username` можно заполнить вручную или дать приложению получить его через Bot API.
- Для запуска support-бота нужен не только `support_bot_token`, но и `support_group_id` в `bot_settings`.
- `email_prompt_enabled` относится только к YooKassa и влияет на запрос email перед созданием YooKassa-платежа.
- Если `email_prompt_enabled=false`, для YooKassa должен быть указан реальный `receipt_email`. Placeholder-адреса вроде `example@example.com` игнорируются, и метод оплаты YooKassa не показывается пользователю как доступный.
- Backup/import из админки не включает и не применяет `.env` автоматически: это отдельные опции в форме.
- После запуска основная операционная конфигурация редактируется через `/settings`.
- Если меняется только `.env`, это не гарантирует обновление значений в БД без ручной синхронизации.
- Если вручную меняется `FLASK_SECRET_KEY`, все существующие Flask-сессии админки станут недействительными, и администратору нужно будет войти снова.

## Платёжные webhook-и

- YooKassa webhook повторно проверяет платёж через YooKassa API, сверяет статус, сумму и валюту `RUB`.
- CryptoBot webhook при настроенном `cryptobot_token` требует HMAC-подпись Crypto Pay. Path-secret endpoint оставлен только для совместимости маршрута, но не заменяет HMAC при наличии token.
- Telegram Stars сверяет валюту `XTR` и ожидаемое количество Stars, сохранённое при создании invoice.
- P2P-заявки подтверждаются вручную администратором; пользователь может отправить на проверку только свою заявку.
- Если оплаченный CryptoBot webhook приходит без локальной pending-транзакции, backend возвращает `503`, чтобы провайдер повторил доставку; `200` отдаётся только для уже оплаченной или уже обрабатываемой локальной транзакции.

## Примечание по trial

- В текущей логике trial для VPN ведёт себя как глобальная подписка и выдаёт общую `/sub/...` ссылку.
- Trial доступен только до первой платной VPN-подписки. Если пользователь сначала купил VPN, кнопка trial больше не показывается и старые callback-кнопки не выдают пробный доступ.
- Основная рабочая настройка длительности сейчас берётся из `trial_duration_days`.
- `trial_duration_value` и `trial_duration_unit` сохраняются в БД, но не являются основным источником длительности в текущем коде.
- Активный trial покрывает все включённые XUI-хосты так же, как paid global.
- Платёж за `ALL` финализируется как `paid` только после успешной записи всех включённых XUI-хостов. Если часть хостов временно не выдалась, транзакция остаётся в retry, а повторная выдача использует сохранённую абсолютную дату окончания подписки.
- Scheduler обрабатывает active trial как глобальную подписку и отправляет одно уведомление на пользователя/окно окончания, а не по одному уведомлению на каждый технический XUI-хост.
- XUI-тарифы должны быть только `host_name=ALL`; per-host XUI-тарифы в админке не создаются и не выдаются вручную.

## Примечание по 3x-ui API

- Проект закрепляет `py3xui==0.7.0`: Bearer token и CSRF-login используются через штатный SDK API.
- Для старых панелей используется legacy API `/panel/api/inbounds/*`.
- Для актуальных панелей приоритетно используется `/panel/api/clients/*`, а legacy API остаётся fallback.
- Hysteria/Hysteria2 обслуживаются через raw JSON API, пока SDK не моделирует поле клиента `auth`.
- При добавлении хоста админка проверяет не только чтение inbound, но и запись: создаёт и удаляет тестового клиента. Если preflight не проходит, такой хост нельзя считать рабочим для продаж и trial.
