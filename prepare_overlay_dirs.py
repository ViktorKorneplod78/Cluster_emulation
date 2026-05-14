import argparse
import os
import networkx as nx


def main():
    parser = argparse.ArgumentParser(
        description='Создать upperdir и workdir для каждого узла GML-графа'
    )
    parser.add_argument(
        'gml_file',
        help='Путь к файлу графа в формате GML'
    )
    args = parser.parse_args()

    # Читаем граф
    try:
        G = nx.read_gml(args.gml_file)
    except Exception as e:
        print(f"Ошибка чтения GML-файла: {e}")
        return

    base_dir = os.getcwd()

    for node_id, node_attrs in G.nodes(data=True):
        # Используем hostname; если отсутствует — идентификатор узла
        hostname = node_attrs.get('hostname', str(node_id))
        node_dir = os.path.join(base_dir, hostname)
        upper_dir = os.path.join(node_dir, 'upperdir')
        work_dir = os.path.join(node_dir, 'workdir')

        # Создаём директории (включая родительскую node_dir)
        os.makedirs(upper_dir, exist_ok=True)
        os.makedirs(work_dir, exist_ok=True)

        print(f"Создано: {upper_dir}")
        print(f"Создано: {work_dir}")


if __name__ == '__main__':
    main()