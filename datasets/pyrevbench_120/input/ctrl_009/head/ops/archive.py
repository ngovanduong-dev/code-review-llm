import os
def pack(name):
    os.system(f'tar -cf out.tar {name}')
