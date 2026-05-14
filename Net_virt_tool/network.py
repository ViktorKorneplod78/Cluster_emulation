import asyncio
import json
import pathlib
import socket
import paramiko
import paramiko.transport
import time
import logging

import networkx as nx
import psutil

import cmd_utility
import main_calculations
from constants_and_variables import *
from net_io_helpers import *
from ipaddress import IPv4Address

id_to_client: dict[int, IOHelper] = dict()
vm_id_to_ssh_client: dict[int, paramiko.SSHClient] = dict()
id_to_ips: dict[int, list[tuple]] = dict()

hostname_to_id: dict[str, int] = dict()
id_to_hostname: dict[int, str] = dict()

action: str
phys_graph: nx.Graph
vm_mapping_graph: nx.Graph


def custom_ipv4_serializer(obj):
    if isinstance(obj, IPv4Address):
        return str(obj)
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


def parse_message_to_dict(message: str) -> dict:
    if len(message) > MESSAGE_MAX_LEN:
        main_logger.error(f"Received {len(message)} bytes, that is bigger that limit {MESSAGE_MAX_LEN}")
        message = message[:MESSAGE_MAX_LEN]
    return json.loads(message)


def get_str_from_dict(message_fields: dict) -> str:
    return json.dumps(message_fields, default=custom_ipv4_serializer)


async def send_dict(io_helper: IOHelper, my_dict: dict):
    await io_helper.send(get_str_from_dict(my_dict))


async def send_text_message(io_helper: IOHelper, message: str):
    message_fields = {"message_type": "info",
                      "text": message,
                      }
    await send_dict(io_helper, message_fields)


async def send_hello(io_helper: IOHelper, hostname: str):
    data: list[tuple] = []
    for NIC_name, value in psutil.net_if_addrs().items():
        for cur_add_info in value:
            if (cur_add_info.family != socket.AF_INET) or cur_add_info.address == "127.0.0.1" or cur_add_info.address == "10.0.2.15":
                continue
            data.append((cur_add_info.address, cur_add_info.netmask))

    message_fields = {"message_type": "hello",
                      "hostname": hostname,
                      "ips": data,
                      }
    await send_dict(io_helper, message_fields)


async def send_measure(io_helper: IOHelper, target: str, nodes: list[int]):
    message_fields = {"message_type": "measure",
                      "target": target,
                      "nodes": nodes,
                      }
    await send_dict(io_helper, message_fields)


async def send_measure_answer(io_helper: IOHelper, nodes: list[int], speed: str, rtt: str):
    message_fields = {"message_type": "measure_answer",
                      "nodes": nodes,
                      "speed": speed,
                      "rtt": rtt,
                      }
    await send_dict(io_helper, message_fields)


async def send_start_vms(io_helper: IOHelper, vms_ids_and_hostnames: list[tuple], nets: list[list[tuple]]):
    message_fields = {"message_type": "start_vms",
                      "vms_ids_and_hostnames": vms_ids_and_hostnames,
                      "nets": nets,
                      }
    await send_dict(io_helper, message_fields)


async def send_vm_send(io_helper: IOHelper, vm_id: int, script: str):
    """Отправляет клиенту команду выполнить bash-скрипт на указанной ВМ."""
    message_fields = {
        "message_type": "vm_send",
        "vm_id": vm_id,
        "script": script
    }
    await send_dict(io_helper, message_fields)


async def send_vm_send_answer(io_helper: IOHelper, vm_id: int, exit_code: int, stdout: str, stderr: str):
    """Клиент возвращает результат выполнения скрипта на ВМ."""
    message_fields = {
        "message_type": "vm_send_answer",
        "vm_id": vm_id,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr
    }
    await send_dict(io_helper, message_fields)


async def try_to_run_main_loop():
    machine_nodes = list(filter(lambda x: x[1].get("type", "") == "machine", phys_graph.nodes(data=True)))
    if len(id_to_ips) == len(machine_nodes):
        asyncio.create_task(main_calculations.main_loop(
            phys_graph=phys_graph,
            vm_mapping_graph=vm_mapping_graph,
            id_to_ips=id_to_ips,
            id_to_client=id_to_client,
            hostname_to_id=hostname_to_id,
            action=action,
            save_file=True,
        ))


async def handle_connection_from_client(reader, writer):
    """Серверная часть – обработка подключений от клиентов."""
    remote_address = writer.get_extra_info("peername")
    remote_address_str = ":".join(map(str, remote_address))

    main_logger.info(f"Client connected from {remote_address}")

    io_helper: IOHelper = PlainIOHelper(reader, writer)
    client_id: int = None
    try:
        while True:
            data = await io_helper.receive()
            if data is None or len(data) == 0:
                break
            message: str = data.decode()
            main_logger.debug(f"Received {len(message):07} bytes from {remote_address_str}")
            main_logger.debug(f"Received {message!r} from {remote_address_str}")

            try:
                message_fields = parse_message_to_dict(message)

                match message_fields["message_type"]:
                    case "hello":
                        client_id = hostname_to_id[message_fields["hostname"]]
                        id_to_client[client_id] = io_helper
                        id_to_ips[client_id] = message_fields["ips"]
                        await try_to_run_main_loop()

                    case "measure_answer":
                        nodes = message_fields["nodes"]
                        speed = int(message_fields["speed"])
                        rtt = float(message_fields["rtt"])
                        delay_average = rtt / (len(nodes) - 1) / 2
                        for i in range(len(nodes) - 1):
                            cur_speed = phys_graph[nodes[i]][nodes[i + 1]].get("speed", 0)
                            if cur_speed < speed:
                                phys_graph[nodes[i]][nodes[i + 1]]["speed"] = speed
                            cur_delay = phys_graph[nodes[i]][nodes[i + 1]].get("delay", 0)
                            if cur_delay < delay_average:
                                phys_graph[nodes[i]][nodes[i + 1]]["delay"] = delay_average

                    case "vm_send_answer":
                        vm_id = message_fields["vm_id"]
                        exit_code = message_fields["exit_code"]
                        stdout = message_fields["stdout"]
                        stderr = message_fields["stderr"]
                        main_logger.info(f"VM {vm_id} script finished with exit {exit_code}")
                        main_logger.debug(f"STDOUT: {stdout}\nSTDERR: {stderr}")
                        # Здесь можно сохранить результат или отправить пользователю

                    case _:
                        raise ValueError("Bad message")

            except (ValueError, KeyError) as e:
                await send_text_message(io_helper, "The error has occurred:" + str(e))
            except (RuntimeError,) as e:
                await send_text_message(io_helper, str(e))
                break

    except asyncio.TimeoutError:
        main_logger.warning(f"Connection from {remote_address_str} timed out")
    except (ConnectionError,):
        main_logger.warning(f"Connection error with {remote_address_str}")
    main_logger.info(f"Close the connection with {remote_address_str}")
    writer.close()


def generate_ospf_config(router_id: str, interfaces: list[tuple]) -> str:
    """
    Генерирует конфигурацию для BIRD (OSPFv2).
    interfaces: список (iface_name, ip_with_prefix, cost?).
    """
    conf_lines = [
        "log syslog all;",
        f"router id {router_id};",
        "",
        "protocol device {",
        "    scan time 10;",
        "}",
        "",
        "protocol kernel {",
        "    scan time 20;",
        "    import none;",
        "    export all;",
        "}",
        "",
        "protocol ospf v2 {",
        "    ecmp yes;",
        "    area 0.0.0.0 {"
    ]

    for iface, ip_with_mask, _ in interfaces:
        conf_lines.append(f'        interface "{iface}" {{ cost 10; }};')

    conf_lines.append("    };")
    conf_lines.append("}")
    return "\n".join(conf_lines)


def configure_vm(port, nets, vm_id, hostname):
    """
    Первичная настройка сети на ВМ.
    Параметры:
        port – SSH-порт (2200+vm_id)
        nets – список кортежей (guest_ip, peer_ip, speed, delay, vlanid) – как в cmd_utility
        vm_id, hostname – идентификаторы
    """
    try:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname="localhost",
            port=port,
            username='root',
            password='root',
            timeout=10,
            banner_timeout=15
        )

        # Получаем список интерфейсов, которые были созданы при запуске ВМ
        # (они сохранены в cmd_utility.vm_configs[vm_id]["guest_interfaces"])
        guest_ifaces = cmd_utility.vm_configs.get(vm_id, {}).get("guest_interfaces", [])
        # guest_ifaces – список кортежей (iface_name, guest_ip, netmask)
        # Например: [("eth0", "10.0.0.1", "24"), ("eth1", "10.0.0.2", "24")]

        # Если guest_ifaces не заполнены (например, из-за старого формата nets), попробуем
        # извлечь IP непосредственно из nets (первый элемент каждого кортежа)
        if not guest_ifaces and nets:
            guest_ifaces = [(f"eth{idx}", net[0], "24") for idx, net in enumerate(nets)]

        # Назначаем IP-адреса на интерфейсы (на всякий случай, хотя они уже заданы в append)
        for iface, ip, netmask in guest_ifaces:
            cmd_up = f"ip link set dev {iface} up"
            cmd_addr = f"ip addr add {ip}/{netmask} dev {iface}"
            client.exec_command(cmd_up)
            client.exec_command(cmd_addr)
            main_logger.info(f"Configured {iface} on {hostname} with {ip}/{netmask}")

        # Генерируем конфигурацию OSPF
        router_id = guest_ifaces[0][1] if guest_ifaces else "1.1.1.1"
        ospf_interfaces = [(iface, f"{ip}/{netmask}", 10) for (iface, ip, netmask) in guest_ifaces]
        ospf_config = generate_ospf_config(router_id, ospf_interfaces)

        # Записываем конфиг bird
        try:
            with client.open_sftp() as sftp:
                with sftp.file('/etc/bird/bird.conf', 'w') as f:
                    f.write(ospf_config)
        except FileNotFoundError:
            # Если bird не установлен, просто логируем; в реальной системе он должен быть в образе
            main_logger.warning(f"Bird not found on {hostname}, OSPF config not written")

        # Запускаем bird
        client.exec_command('systemctl enable bird 2>/dev/null')
        client.exec_command('systemctl restart bird 2>/dev/null')

        # Дополнительные настройки
        extra_commands = [
            "sysctl -w net.ipv4.ip_forward=1",
            "sysctl -w net.ipv6.conf.all.forwarding=0",
            "systemctl stop ufw; systemctl disable ufw 2>/dev/null || true"
        ]
        for cmd in extra_commands:
            stdin, stdout, stderr = client.exec_command(cmd)
            exit_status = stdout.channel.recv_exit_status()
            if exit_status != 0:
                main_logger.warning(f"Command {cmd} on {hostname} exited with {exit_status}")

        vm_id_to_ssh_client[vm_id] = client
        main_logger.info(f"{hostname} configured successfully")

    except (paramiko.SSHException, paramiko.AuthenticationException,
            socket.timeout, ConnectionRefusedError, ConnectionResetError,
            TimeoutError, OSError) as e:
        main_logger.error(f"Error connecting to {hostname}: {str(e)}")
        if 'client' in locals() and client:
            client.close()


async def handle_connection_to_server(reader, writer, hostname: str):
    """Клиентская часть – взаимодействие с сервером."""
    main_logger.info(f"Connected to server")
    io_helper: IOHelper = PlainIOHelper(reader, writer)
    await send_hello(io_helper, hostname)

    try:
        while True:
            data = await io_helper.receive()
            if data is None or len(data) == 0:
                break
            message: str = data.decode()
            main_logger.debug(f"Received {len(message):07} bytes from server")
            main_logger.debug(f"Received {message!r} from server")

            try:
                message_fields = parse_message_to_dict(message)

                match message_fields["message_type"]:
                    case "measure":
                        target_ip = message_fields["target"]
                        nodes = message_fields["nodes"]
                        print("Starting measuring")
                        speed = cmd_utility.test_speed(target_ip)
                        delay = cmd_utility.test_rtt(target_ip)
                        print("Done measuring")
                        await send_measure_answer(io_helper, nodes, speed, delay)

                    case "start_vms":
                        cmd_utility.prepare_for_vms()
                        vms_ids_and_hostnames = message_fields["vms_ids_and_hostnames"]
                        nets = message_fields["nets"]

                        for index in range(len(vms_ids_and_hostnames)):
                            cmd_utility.construct_and_start_vm(vms_ids_and_hostnames[index], nets[index])
                            main_logger.info(f"{vms_ids_and_hostnames[index][1]} started.")

                        time.sleep(30)
                        logging.getLogger("paramiko").setLevel(logging.CRITICAL)

                        for index in range(len(vms_ids_and_hostnames)):
                            vm_id = vms_ids_and_hostnames[index][0]
                            hostname_vm = vms_ids_and_hostnames[index][1]
                            port = 2200 + vm_id

                            print(f"Waiting for {hostname_vm}'s port {port}...")
                            wait_for_port(port)
                            print(f"{hostname_vm}'s port {port} available. Waiting for ssh...")
                            wait_for_ssh(port)
                            print(f"Connected to {hostname_vm}'s ssh server. Starting configuration...")
                            configure_vm(port, nets[index], vm_id, hostname_vm)
                            print(f"Done configuring {hostname_vm}")

                    case "vm_send":
                        vm_id = message_fields["vm_id"]
                        script = message_fields["script"]
                        ssh_client = vm_id_to_ssh_client.get(vm_id)
                        if ssh_client is None:
                            await send_vm_send_answer(io_helper, vm_id, -1, "", f"VM {vm_id} not found")
                            break
                        try:
                            stdin, stdout, stderr = ssh_client.exec_command(script)
                            exit_code = stdout.channel.recv_exit_status()
                            out_text = stdout.read().decode('utf-8', errors='replace')
                            err_text = stderr.read().decode('utf-8', errors='replace')
                            await send_vm_send_answer(io_helper, vm_id, exit_code, out_text, err_text)
                        except Exception as e:
                            await send_vm_send_answer(io_helper, vm_id, -2, "", str(e))

                    case _:
                        raise ValueError("Bad message")

            except (ValueError, KeyError) as e:
                main_logger.debug(e)
            except (RuntimeError,) as e:
                main_logger.debug(e)

    except asyncio.TimeoutError:
        main_logger.warning(f"Connection from server timed out")
    except (ConnectionError,):
        main_logger.warning(f"Connection error with server")
    main_logger.info(f"Close the connection with server")
    writer.close()


async def main_server(phys_graph_path: pathlib.PosixPath, vm_mapping_graph_path: pathlib.PosixPath, cur_action: str):
    global action, phys_graph, vm_mapping_graph
    action = cur_action
    phys_graph = nx.read_gml(phys_graph_path, "id")
    vm_mapping_graph = nx.read_gml(vm_mapping_graph_path, "id") if vm_mapping_graph_path is not None else None

    # Загружаем конфигурации ВМ из GML в cmd_utility
    if vm_mapping_graph_path:
        cmd_utility.load_vm_configs_from_gml(vm_mapping_graph_path)

    for node_id, node_data in phys_graph.nodes(data=True):
        hostname_to_id[node_data["hostname"]] = node_id
        id_to_hostname[node_id] = node_data["hostname"]

    server_plain = await asyncio.start_server(handle_connection_from_client, host=HOST, port=PORT,
                                              family=socket.AF_INET)
    main_logger.info(f"Server started!")

    # Пример: через некоторое время отправить тестовый скрипт на ВМ с id=0
    async def send_test_script():
        await asyncio.sleep(120)  # ждём, пока все ВМ запустятся и сконфигурируются
        for client_id, io_helper in id_to_client.items():
            await send_vm_send(io_helper, 0, "echo 'Hello from server' && hostname && ip a")

    asyncio.create_task(send_test_script())

    await server_plain.wait_closed()


async def main_client(hostname: str, host: str):
    cmd_utility.start_server()
    reader, writer = await asyncio.open_connection(host=host, port=PORT, family=socket.AF_INET)
    await handle_connection_to_server(reader, writer, hostname)
    cmd_utility.stop_server()
    main_logger.info(f"Client finished")


def wait_for_port(port):
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(2)
                s.connect(("localhost", port))
                return
        except (socket.timeout, ConnectionRefusedError):
            time.sleep(5)


def wait_for_ssh(port):
    while True:
        try:
            with paramiko.SSHClient() as temp_client:
                temp_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                temp_client.connect("localhost",
                                    port=port,
                                    username='root',
                                    password='root',
                                    timeout=10,
                                    banner_timeout=15)
            return
        except (paramiko.SSHException, OSError, paramiko.transport.SSHException, socket.error, TimeoutError):
            time.sleep(5)