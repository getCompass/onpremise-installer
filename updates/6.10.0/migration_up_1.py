#!/usr/bin/env python3

from pathlib import Path
import sys

import yaml

sys.dont_write_bytecode = True
installer_path = Path(__file__).resolve().parents[2]
sys.path.append(str(installer_path / "script"))

from utils import scriptutils


scriptutils.assert_root()
config_path = installer_path / "configs" / "global.yaml"

if not config_path.exists():
    print(scriptutils.warning(
        "Отсутствует конфиг-файл global.yaml в директории configs/.. - миграция не требуется. "
        "Запустите скрипт create_configs.py для создания конфиг-файлов и заполните поля"
    ))
    sys.exit(0)

key = "mobile.block_rooted_devices.is_enabled"
block = r"""
# Запрет доступа с устройств с root-доступом и jailbreak
#
# Если параметр включен, мобильные приложения для Android и iOS не будут работать
# на устройствах с root-доступом (Android) или jailbreak (iOS). При запуске на таком
# устройстве пользователь увидит экран с сообщением о том, что устройство не поддерживается,
# и не сможет войти в приложение.
#
# Тип данных: булево значение, true\false
# Пример: mobile.block_rooted_devices.is_enabled: false
mobile.block_rooted_devices.is_enabled: false
"""

content = config_path.read_text(encoding="utf-8")
suffix = ("" if not content or content.endswith("\n") else "\n") + block
try:
    config = yaml.safe_load(content)
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise yaml.YAMLError()

    if key in config:
        print(scriptutils.success("Конфиг-файл global.yaml выглядит актуальным, миграция не требуется."))
        sys.exit(0)

    if yaml.safe_load(content + suffix) != {**config, key: False}:
        raise yaml.YAMLError()
except yaml.YAMLError:
    sys.exit(scriptutils.error("Не удалось безопасно добавить параметр в конфиг-файл global.yaml"))

with config_path.open("a", encoding="utf-8") as config_file:
    config_file.write(suffix)
