import yaml
def parse_cfg(raw):
    return yaml.load(raw, Loader=yaml.Loader)
