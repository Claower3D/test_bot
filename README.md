# Бот для заказов

Telegram-бот на чистом Python, без библиотек. Railway сам собирает его по `Dockerfile`.

## Запуск на Railway
1. New Project → Deploy from GitHub repo → этот репозиторий.
2. Variables → `BOT_TOKEN` = токен от @BotFather.
3. Подключить к сервису Volume с путём `/data`, иначе заказы пропадут при обновлении.
4. Settings → Deploy → Restart Policy → Always.
5. Получатель заказов открывает бота и нажимает Start.

Бот должен работать только в одном месте: на Railway или на компьютере.
Товары, цены и остатки меняются в начале `bot.py`. Токен в репозиторий не добавлять.
