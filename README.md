# fox-image-mcp v0.2.1 — студия изображений DARK TRACE (Cloudflare Workers, только бесплатный план)

MCP‑сервер для Claude: оригинальные изображения моделью FLUX.2 klein 4B через Cloudflare Workers AI.
**Статус:** локальные тесты 103/103 (модель заменена заглушкой, это не проверка Cloudflare). Владелец разрешил бесплатную интеграцию 2026-12-18; живой тест — после подключения.

## Схема
```
 iPhone: Claude ──(OAuth 2.1 + PKCE, вход паролем владельца)──► Worker /mcp
                                                                 │
                    Durable Object «Ledger» (SQLite) ◄───────────┤  атомарный бюджет, индекс, статусы
                    Workers AI: flux-2-klein-4b      ◄───────────┤  генерация (10 000 Neurons/сутки бесплатно)
                    Workers KV (Base64 как есть, TTL)◄───────────┘  рабочий кэш 7/30 дней
                                                                 │
 Canva (по ссылке) ◄── /img/<id>?exp&sig  (HMAC, 24 ч) ──────────┤
 Рендер‑контейнер  ◄── /export/* (заголовок x-export-key, только approved) ──► /mnt/project-files/fox-media/images/
 GitHub‑архив      ◄── archive_image (ВЫКЛЮЧЕН по умолчанию)
```

## Инструменты для Claude
| Инструмент | Назначение |
|---|---|
| `generate_image` | `prompt`, `preset` (`draft` 576×1024, `final` 1088×1920, `final_lite` 864×1536, `ref` 496×496), до 4 `reference_ids` (только `ref`), `use_reserve` |
| `get_usage` | зарезервированные Neurons за сутки (UTC), бюджет, жёсткий предел, сколько кадров влезет |
| `list_images` | последние картинки и их статусы |
| `approve_image` | одобрить кадр (только одобренные уходят в рендер/архив) |
| `unapprove_image` | отозвать одобрение, пока кадр не выгружен и не в архиве |
| `get_image_link` | подписанная ссылка на 24 ч (например, для Canva) |
| `archive_image` | необязательный GitHub‑архив; выключен без `GITHUB_TOKEN` |

## Лимиты
- Рабочий бюджет `DAILY_PRODUCTION_BUDGET` = 7 000 Neurons/сутки.
- Резерв до жёсткого предела `DAILY_NEURON_CAP` = 8 000 — только с `use_reserve=true`.
- `DAILY_IMAGE_CAP` = 40 картинок/сутки.
- Резерв считается по худшей оценке до вызова модели, атомарно (Durable Object). Ошибка модели → резерв возвращается.
- Бесплатный план Cloudflare без карты: выше 10 000 Neurons запросы падают с ошибкой, денег не списывается.

## Секреты (никогда не в GitHub, никогда в чат, никогда в URL)
Задаются в панели Cloudflare: Worker → Settings → Variables and Secrets → тип **Secret**. Генерировать в приложении «Пароли» на iPhone.
| Секрет | Обязателен | Требование |
|---|---|---|
| `OWNER_PASSWORD` | да | ≥ 12 символов |
| `LINK_SECRET` | да | ≥ 32 символа |
| `EXPORT_KEY` | да (для рендера) | ≥ 32 символа, другой, чем остальные |
| `API_KEY` | нет | ≥ 32; нужен для входа по заголовку и для `/admin/revoke-all` |
| `GITHUB_TOKEN` | нет | не задавать, пока архив GitHub не нужен |

## Инструкция владельцу (после разрешения на развёртывание, ≈ 20 минут с iPhone)
1. **Код:** публичный репозиторий `Vetal9001/fox-image-mcp`, ветка `main`, код в корне (решение владельца 2026-12-18). Секретов в коде нет — они задаются только в Cloudflare.
2. **Cloudflare:** dash.cloudflare.com → регистрация → план **Free**. Карту не вводить. Если где‑то просят карту — остановиться и написать в поток.
3. Workers & Pages → Create → Import a repository → GitHub → `fox-image-mcp` → Branch `main` → Root directory пустой → Deploy. Будут созданы 2 KV и Durable Object.
4. Скопировать адрес вида `https://fox-image-mcp.<имя>.workers.dev` и прислать в поток (это не секрет). Сервер сам использует свой адрес; Claude позже пропишет его в `PUBLIC_URL`.
5. Worker → Settings → Variables and Secrets → добавить секреты из таблицы (тип Secret).
6. Claude → Настройки → Connectors → Add custom connector → URL `https://fox-image-mcp.<имя>.workers.dev/mcp` → Connect → страница входа → пароль владельца → Allow.
7. **Рендер‑контейнер:** [Project settings](#project-settings/environment) → Cloud environment → Add cloud environment → Network access: добавить домен Worker в Allowed domains; `EXPORT_KEY` — в Network secrets для этого домена (заголовок `x-export-key`), а если раздела нет — переменная окружения `FOX_EXPORT_KEY`; `FOX_IMAGE_URL` = адрес Worker.
8. Аварийное отключение: Cloudflare → Worker → Settings → Disable; или сменить `OWNER_PASSWORD` (все прежние сессии Claude отзываются при первом же запросе); или `POST /admin/revoke-all` (заголовок `x-api-key`).
9. Проверка ключа экспорта без его показа: в контейнере `python3 tools/fox_pull_images.py --ping` → `True`.

## Проверка локально (без Cloudflare)
```
npm install && npm run check
npm run dev:test            # wrangler dev с поддельной моделью и тестовыми лимитами (2000/2500, токен 60 с)
python3 test/run_tests.py   # основной набор, результат в test/results.json
# смена пароля: run_pw_change.py 1 → перезапуск с другим OWNER_PASSWORD → run_pw_change.py 2
```
Тестовые секреты кладутся в `.dev.vars` (в `.gitignore`).
