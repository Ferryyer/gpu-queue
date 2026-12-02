"""Small, offline CUDA smoke worker. gpuq runs one copy per approved device."""
import os
from pathlib import Path


def main():
    print('phase=import-torch', flush=True)
    import torch
    import torch.distributed as dist

    rank = int(os.environ['LOCAL_RANK'])
    world_size = int(os.environ['WORLD_SIZE'])
    scratch = Path(os.environ['GPUQ_SMOKE_DIR'])

    print(f'phase=cuda-index cuda:{rank} world_size={world_size}', flush=True)
    visible_count = torch.cuda.device_count()
    if visible_count != world_size or not 0 <= rank < visible_count:
        raise RuntimeError(f'CUDA index {rank} with {visible_count} visible devices, expected {world_size}')
    torch.cuda.set_device(rank)
    value = torch.tensor([rank + 1], device=f'cuda:{rank}')

    print('phase=generate-cache', flush=True)
    cache = scratch / f'rank-{rank}.bin'
    cache.write_bytes(int(value.item()).to_bytes(8, 'little'))
    if int.from_bytes(cache.read_bytes(), 'little') != rank + 1:
        raise RuntimeError('Tiny cache did not round trip')

    if world_size > 1:
        print('phase=nccl-rendezvous', flush=True)
        dist.init_process_group('nccl', init_method=(scratch / 'rendezvous').as_uri(),
                                rank=rank, world_size=world_size)
        print('phase=nccl-all-reduce', flush=True)
        dist.all_reduce(value)
        expected = world_size * (world_size + 1) // 2
        if value.item() != expected:
            raise RuntimeError(f'NCCL all_reduce returned {value.item()}, expected {expected}')
        print('phase=nccl-teardown', flush=True)
        dist.destroy_process_group()
    print('phase=passed', flush=True)


if __name__ == '__main__':
    main()
