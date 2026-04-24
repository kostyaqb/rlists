#!/usr/bin/env bash
set -e

echo "📦 Установка RLists Telegram Bot..."

# Проверка зависимостей
if ! command -v docker &> /dev/null || ! docker compose version &> /dev/null; then
    echo "❌ Ошибка: требуются Docker и Docker Compose (v2+)"
    echo "Установите: https://docs.docker.com/engine/install/"
    exit 1
fi

# Остановка предыдущей версии (если есть)
docker compose down --remove-orphans 2>/dev/null || true

echo ""
echo "🔧 Введите конфигурацию:"
read -p "  Email: " EMAIL
read -sp "  Password: " PASSWORD; echo
read -p "  Folder: " FOLDER
read -sp "  Bot Token: " BOT_TOKEN; echo
read -p "  Chat ID: " CHAT_ID

# Генерация валидного JSON
cat > config.json << JSONEOF
{
  "email": "$EMAIL",
  "password": "$PASSWORD",
  "folder": "$FOLDER",
  "bot_token": "$BOT_TOKEN",
  "chat_id": "$CHAT_ID"
}
JSONEOF

echo "✅ config.json создан"
echo "🐳 Сборка и запуск..."
docker compose up -d --build

echo ""
echo "🚀 Установка завершена!"
echo "📜 Логи в реальном времени: docker compose logs -f"
echo "🛑 Остановить: docker compose down"
