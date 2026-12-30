import logging
from time import sleep
from typing import Dict, Mapping, Optional, Tuple


# веса нод в 2-нодовом Galera-кластере (без арбитра):
# MASTER (вес 2) сохраняет большинство (2/3) при отказе BACKUP или разрыве сети;
# BACKUP (вес 1) уходит в non-primary, предотвращая split-brain, и забирает кворум
# через pc.bootstrap=1 только при переключении Keepalived в MASTER
MASTER_PC_WEIGHT = 2
BACKUP_PC_WEIGHT = 1

# порядок важен для динамического применения:
# в Galera evs.keepalive_period < evs.suspect_timeout < evs.inactive_timeout
GALERA_DYNAMIC_OPTIONS = (
    ("evs.inactive_timeout", "PT45S"),
    ("evs.suspect_timeout", "PT15S"),
    ("evs.install_timeout", "PT15S"),
    ("evs.keepalive_period", "PT1S"),
)

# стартовые опции кластера (передаются при CREATE/JOIN CLUSTER и сохраняются в manticore.json)
GALERA_STARTUP_OPTIONS = GALERA_DYNAMIC_OPTIONS + (
    ("pc.recovery", "true"),
    ("gcache.size", "512M"),
)

BOOTSTRAP_VERIFY_TIMEOUT_SEC = 10
BOOTSTRAP_VERIFY_INTERVAL_SEC = 2


# вес ноды по её роли в отказоустойчивой паре
def role_pc_weight(is_master: bool) -> int:
    return MASTER_PC_WEIGHT if is_master else BACKUP_PC_WEIGHT


# формируем полную строку опций Galera для CREATE/JOIN CLUSTER
def build_cluster_options(ssl_options: str, is_master: bool) -> str:
    parts = []

    if ssl_options and ssl_options.strip():
        parts.append(ssl_options.strip().strip(";"))

    parts.append("pc.weight=%d" % role_pc_weight(is_master))

    for key, value in GALERA_STARTUP_OPTIONS:
        parts.append("%s=%s" % (key, value))

    return ";".join(parts)


# SQL-команда установки динамической опции кластера
def build_set_option_command(cluster_name: str, option: str, value) -> str:
    return "SET CLUSTER %s GLOBAL '%s'='%s';" % (cluster_name, option, value)


# SQL-команда получения статусных переменных кластера
def build_show_status_command(cluster_name: str) -> str:
    return "SHOW STATUS LIKE 'cluster_%s_%%';" % cluster_name


# парсим вывод SHOW STATUS LIKE 'cluster_<name>_%' (в batch-режиме mariadb)
def parse_cluster_status(output: str, cluster_name: str) -> Dict:
    prefix = "cluster_%s_" % cluster_name
    raw = {}

    if output:
        for line in output.splitlines():
            line = line.strip()
            if not line:
                continue

            if "\t" in line:
                key, value = line.split("\t", 1)
            else:
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                key, value = parts

            key = key.strip()
            value = value.strip()

            if key.startswith(prefix):
                raw[key[len(prefix):]] = value

    status = raw.get("status", "").strip().lower().replace("-", "_")
    node_state = raw.get("node_state", "").strip().lower()

    size = None
    if "size" in raw:
        try:
            size = int(raw["size"])
        except ValueError:
            size = None

    conf_id = None
    if "conf_id" in raw:
        try:
            conf_id = int(raw["conf_id"])
        except ValueError:
            conf_id = None

    return {
        "exists": bool(raw),
        "status": status,
        "node_state": node_state,
        "size": size,
        "conf_id": conf_id,
        "nodes_view": raw.get("nodes_view", ""),
        "raw": raw,
    }


# определяем действие для автопроверки/восстановления кластера manticore
def plan_manticore_reconcile_action(parsed_status: Mapping, is_master: bool, is_master_blocked: bool = False) -> str:
    if not parsed_status.get("exists"):
        return "missing-cluster"

    status = parsed_status.get("status", "")
    node_state = parsed_status.get("node_state", "")

    if is_master:
        if status == "primary":
            return "ok"

        if status == "non_primary":
            if is_master_blocked:
                return "blocked"

            # нода в процессе незавершённого SST (joining) или destroyed не имеет полного состояния:
            # принудительный bootstrap на ней не сработает и небезопасен
            if node_state in ("joining", "destroyed"):
                return "needs-manual-recovery"

            return "bootstrap"

        return "needs-manual-recovery"

    # BACKUP никогда не делает pc.bootstrap
    if status == "primary" and node_state in ("synced", "donor", "joining", ""):
        return "ok"

    if status in ("recovery_required", "recovery-required"):
        return "needs-manual-recovery"

    return "non-primary-backup"


# параметры подключения к manticore текущего сервера
def get_manticore_connection_params(current_values: Mapping) -> Optional[Tuple[str, str, int, str]]:
    mysql_server_id = current_values.get("mysql_server_id")
    if not mysql_server_id:
        return None

    cluster_name = current_values.get("manticore_cluster_name")
    if not cluster_name:
        return None

    domino_dict = current_values.get("projects", {}).get("domino", {})
    if not domino_dict:
        return None

    keys_list = list(domino_dict.keys())
    domino = domino_dict[keys_list[0]]
    manticore_host = "manticore-%s" % domino["label"]
    manticore_port = int(domino["service"]["manticore"]["port"])

    service_label = current_values.get("service_label") or ""
    stack_name = "%s-monolith-%s" % (current_values["stack_name_prefix"], service_label)

    return cluster_name, manticore_host, manticore_port, stack_name


# ищем контейнер php-monolith для выполнения команд к manticore по внутренней сети
def find_monolith_container(client, stack_name: str):
    container_list = client.containers.list(
        filters={
            "name": "%s_php-monolith" % stack_name,
            "health": "healthy",
        }
    )
    if container_list:
        return container_list[0]

    # запасной вариант (например, во время переключения keepalived)
    container_list = client.containers.list(
        filters={
            "name": "%s_php-monolith" % stack_name,
            "status": "running",
        }
    )
    if container_list:
        return container_list[0]

    return None


# выполняем SQL-команду в manticore через mariadb внутри php-monolith
def exec_manticore_sql(container, manticore_host: str, manticore_port: int, sql: str, batch: bool = False):
    cmd = ["mariadb", "--skip-ssl"]
    if batch:
        cmd.extend(["--batch", "--skip-column-names"])
    cmd.extend(["-h", manticore_host, "-P", str(manticore_port), "-e", sql])
    return container.exec_run(cmd=cmd, demux=True)


# запрашиваем статус кластера manticore
def fetch_cluster_status(container, manticore_host: str, manticore_port: int, cluster_name: str) -> Optional[Dict]:
    result = exec_manticore_sql(
        container, manticore_host, manticore_port, build_show_status_command(cluster_name), batch=True
    )
    if result.exit_code != 0:
        return None

    stdout = (result.output[0] or b"").decode("utf-8", errors="ignore")
    return parse_cluster_status(stdout, cluster_name)


# применяем динамические параметры Galera (вес по роли + evs-таймауты)
def apply_cluster_runtime_options(container, manticore_host: str, manticore_port: int, cluster_name: str,
                                  is_master: bool, logger=None) -> bool:
    log = logger or logging
    all_ok = True

    options = (("pc.weight", role_pc_weight(is_master)),) + GALERA_DYNAMIC_OPTIONS
    for option, value in options:
        sql = build_set_option_command(cluster_name, option, value)
        result = exec_manticore_sql(container, manticore_host, manticore_port, sql)
        if result.exit_code != 0:
            all_ok = False
            stderr = (result.output[1] or b"").decode("utf-8", errors="ignore").strip()
            stdout = (result.output[0] or b"").decode("utf-8", errors="ignore").strip()
            detail = stderr or stdout
            log.warning("Не удалось применить опцию manticore %s=%s для кластера %s: %s"
                        % (option, value, cluster_name, detail))

    return all_ok


# выполняем pc.bootstrap=1 на мастере и ждём перехода в primary
def _bootstrap_cluster(container, manticore_host: str, manticore_port: int, cluster_name: str, logger=None) -> bool:
    log = logger or logging
    sql = build_set_option_command(cluster_name, "pc.bootstrap", 1)
    result = exec_manticore_sql(container, manticore_host, manticore_port, sql)
    if result.exit_code != 0:
        stderr = (result.output[1] or b"").decode("utf-8", errors="ignore").strip()
        stdout = (result.output[0] or b"").decode("utf-8", errors="ignore").strip()
        log.error("Не удалось выполнить pc.bootstrap=1 для кластера manticore %s: %s"
                  % (cluster_name, stderr or stdout))
        return False

    elapsed = 0
    while elapsed <= BOOTSTRAP_VERIFY_TIMEOUT_SEC:
        parsed = fetch_cluster_status(container, manticore_host, manticore_port, cluster_name)
        if parsed is not None and parsed.get("status") == "primary":
            return True

        elapsed += BOOTSTRAP_VERIFY_INTERVAL_SEC
        if elapsed > BOOTSTRAP_VERIFY_TIMEOUT_SEC:
            break
        sleep(BOOTSTRAP_VERIFY_INTERVAL_SEC)

    return False


# перевод manticore в роль MASTER (вызывается из keepalived_status_changed.py при переходе в MASTER)
def promote_manticore_to_master(client, current_values: Mapping, logger=None) -> str:
    log = logger or logging
    params = get_manticore_connection_params(current_values)
    if params is None:
        return "disabled"

    cluster_name, manticore_host, manticore_port, stack_name = params
    container = find_monolith_container(client, stack_name)
    if container is None:
        log.error("Не найден контейнер monolith для перевода manticore в MASTER")
        return "missing-container"

    parsed = fetch_cluster_status(container, manticore_host, manticore_port, cluster_name)
    if parsed is None:
        log.error("Не удалось получить статус кластера manticore %s при переходе в MASTER" % cluster_name)
        return "error"

    if not parsed["exists"]:
        log.warning("Кластер manticore %s не найден на узле при переходе в MASTER" % cluster_name)
        return "missing-cluster"

    bootstrapped = False
    if parsed["status"] == "non_primary":
        if parsed["node_state"] in ("joining", "destroyed"):
            log.error("Кластер manticore %s в состоянии %s/%s - автоматический bootstrap небезопасен"
                      % (cluster_name, parsed["status"], parsed["node_state"]))
            return "needs-manual-recovery"

        log.info("Кластер manticore %s в состоянии non-primary при переходе в MASTER - выполняем pc.bootstrap=1"
                 % cluster_name)
        if not _bootstrap_cluster(container, manticore_host, manticore_port, cluster_name, logger=log):
            log.error("Кластер manticore %s не перешёл в primary после pc.bootstrap=1" % cluster_name)
            return "bootstrap-failed"
        bootstrapped = True
    elif parsed["status"] != "primary":
        log.error("Кластер manticore %s в неожиданном состоянии %s/%s при переходе в MASTER"
                  % (cluster_name, parsed["status"], parsed["node_state"]))
        return "needs-manual-recovery"

    apply_cluster_runtime_options(container, manticore_host, manticore_port, cluster_name, is_master=True, logger=log)
    log.info("Manticore кластер %s переведён в MASTER (pc.weight=%d)" % (cluster_name, MASTER_PC_WEIGHT))

    return "bootstrapped" if bootstrapped else "ok"


# перевод manticore в роль BACKUP/FAULT (понижаем вес до 1, чтобы не держать большинство)
def demote_manticore_to_backup(client, current_values: Mapping, logger=None) -> str:
    log = logger or logging
    params = get_manticore_connection_params(current_values)
    if params is None:
        return "disabled"

    cluster_name, manticore_host, manticore_port, stack_name = params
    container = find_monolith_container(client, stack_name)
    if container is None:
        log.warning("Не найден контейнер monolith для понижения веса manticore в BACKUP")
        return "missing-container"

    parsed = fetch_cluster_status(container, manticore_host, manticore_port, cluster_name)
    if parsed is None:
        log.warning("Не удалось получить статус кластера manticore %s при переходе в BACKUP" % cluster_name)
        return "error"

    if not parsed["exists"]:
        return "missing-cluster"

    apply_cluster_runtime_options(container, manticore_host, manticore_port, cluster_name, is_master=False, logger=log)
    log.info("Manticore кластер %s переведён в BACKUP (pc.weight=%d)" % (cluster_name, BACKUP_PC_WEIGHT))
    return "ok"


# периодическая сверка и автовосстановление кворума manticore (вызывается из ensure_replication.py)
def reconcile_manticore_cluster(client, current_values: Mapping, is_master: bool,
                                is_master_blocked: bool = False, logger=None) -> str:
    log = logger or logging
    params = get_manticore_connection_params(current_values)
    if params is None:
        return "disabled"

    cluster_name, manticore_host, manticore_port, stack_name = params
    container = find_monolith_container(client, stack_name)
    if container is None:
        log.error("Не найден контейнер monolith для проверки кластера manticore")
        return "missing-container"

    parsed = fetch_cluster_status(container, manticore_host, manticore_port, cluster_name)
    if parsed is None:
        log.error("Не удалось получить статус кластера manticore %s" % cluster_name)
        return "error"

    action = plan_manticore_reconcile_action(parsed, is_master=is_master, is_master_blocked=is_master_blocked)

    if action == "missing-cluster":
        log.warning("Кластер manticore %s не найден на узле" % cluster_name)
        return "missing-cluster"

    if action == "ok":
        apply_cluster_runtime_options(container, manticore_host, manticore_port, cluster_name,
                                      is_master=is_master, logger=log)
        return "ok"

    if action == "blocked":
        log.warning("Автовосстановление кворума manticore %s пропущено: установлена блокировка block_master"
                    % cluster_name)
        return "blocked"

    if action == "bootstrap":
        log.warning("Кластер manticore %s на мастере в состоянии non-primary (%s) - выполняем pc.bootstrap=1"
                    % (cluster_name, parsed["node_state"]))
        if not _bootstrap_cluster(container, manticore_host, manticore_port, cluster_name, logger=log):
            log.error("Не удалось восстановить кворум manticore %s через pc.bootstrap=1" % cluster_name)
            return "bootstrap-failed"

        apply_cluster_runtime_options(container, manticore_host, manticore_port, cluster_name,
                                      is_master=True, logger=log)
        log.info("Кворум manticore %s восстановлен на мастере (pc.weight=%d)" % (cluster_name, MASTER_PC_WEIGHT))
        return "bootstrapped"

    if action == "non-primary-backup":
        log.warning("Кластер manticore %s на backup в состоянии %s/%s - ожидаем переподключения к мастеру"
                    % (cluster_name, parsed["status"], parsed["node_state"]))
        apply_cluster_runtime_options(container, manticore_host, manticore_port, cluster_name,
                                      is_master=False, logger=log)
        return "non-primary-backup"

    log.error("Кластер manticore %s в состоянии %s/%s - требуется ручное восстановление"
              % (cluster_name, parsed["status"], parsed["node_state"]))
    return "needs-manual-recovery"
