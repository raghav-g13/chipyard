// Prefetcher smoke microbenchmark (single hart).
//
// Short kernels with patterns the study prefetchers should cover, each over a working set
// larger than the L1D (and, for the big ones, the private L2). Reports cycles per kernel and
// checks results, so a prefetcher that corrupts data or deadlocks the memory system fails.
//
//   1. stream     - sequential read of 512 KiB              (next-line / stream / BOP)
//   2. stride     - stride-5-lines read                     (stride, IPCP CS, Berti)
//   3. two-stride - two interleaved streams with different strides (per-PC / delta prefetchers)
//   4. footprint  - repeated sparse footprint inside each 2 KiB region (Bingo / SMS-like)
//   5. chase      - dependent pointer chase over a random permutation (should NOT be helped)
//
// Exit code 0 = pass, otherwise the failing kernel number.

#include <riscv-pk/encoding.h>
#include <stdio.h>
#include <stdint.h>

#define LINE        64
#define BIG_BYTES   (512 * 1024)
#define BIG_WORDS   (BIG_BYTES / 8)
#define CHASE_NODES 4096                 // 4096 * 64 B = 256 KiB

static uint64_t big[BIG_WORDS] __attribute__((aligned(4096)));
static uint64_t big2[BIG_WORDS / 2] __attribute__((aligned(4096)));
struct node { struct node *next; uint64_t pad[7]; };
static struct node nodes[CHASE_NODES] __attribute__((aligned(4096)));

static inline uint64_t cycles(void) { return read_csr(mcycle); }

static uint64_t rng = 0x9e3779b97f4a7c15ull;
static uint64_t xorshift(void) { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return rng; }

// Touch with a different stride first so the measured pass is mostly L2/LLC hits or misses,
// depending on size, rather than cold misses to DRAM-init behaviour.
static void init(void) {
  for (uint64_t i = 0; i < BIG_WORDS; i++) big[i] = i * 3 + 1;
  for (uint64_t i = 0; i < BIG_WORDS / 2; i++) big2[i] = i ^ 0x55;
  // Random cyclic permutation (Sattolo).
  static uint32_t perm[CHASE_NODES];
  for (uint32_t i = 0; i < CHASE_NODES; i++) perm[i] = i;
  for (uint32_t i = CHASE_NODES - 1; i > 0; i--) {
    uint32_t j = xorshift() % i;
    uint32_t t = perm[i]; perm[i] = perm[j]; perm[j] = t;
  }
  for (uint32_t i = 0; i < CHASE_NODES; i++)
    nodes[perm[i]].next = &nodes[perm[(i + 1) % CHASE_NODES]];
}

int main(void) {
  init();
  uint64_t t, s;

  // 1. stream
  t = cycles(); s = 0;
  for (uint64_t i = 0; i < BIG_WORDS; i += LINE / 8) s += big[i];
  t = cycles() - t;
  uint64_t want = 0;
  for (uint64_t i = 0; i < BIG_WORDS; i += LINE / 8) want += i * 3 + 1;
  printf("stream     %8lu cycles (%lu lines)\n", t, (uint64_t)(BIG_WORDS / (LINE / 8)));
  if (s != want) return 1;

  // 2. constant stride (5 lines)
  t = cycles(); s = 0; want = 0;
  for (uint64_t i = 0; i < BIG_WORDS; i += 5 * LINE / 8) { s += big[i]; want += i * 3 + 1; }
  t = cycles() - t;
  printf("stride5    %8lu cycles\n", t);
  if (s != want) return 2;

  // 3. two interleaved strides (2 lines in big, 3 lines in big2)
  t = cycles(); s = 0; want = 0;
  for (uint64_t i = 0, j = 0; i < BIG_WORDS && j < BIG_WORDS / 2; i += 2 * LINE / 8, j += 3 * LINE / 8) {
    s += big[i] + big2[j]; want += (i * 3 + 1) + (j ^ 0x55);
  }
  t = cycles() - t;
  printf("two-stride %8lu cycles\n", t);
  if (s != want) return 3;

  // 4. footprint: lines {0,1,3,7,12,20,31} of every 2 KiB region, regions visited in order;
  //    two passes so spatial-pattern prefetchers can learn on the first.
  static const int fp[] = {0, 1, 3, 7, 12, 20, 31};
  uint64_t tfp = 0;
  for (int pass = 0; pass < 2; pass++) {
    t = cycles(); s = 0; want = 0;
    for (uint64_t r = 0; r < BIG_BYTES / 2048; r++)
      for (unsigned k = 0; k < sizeof(fp) / sizeof(fp[0]); k++) {
        uint64_t i = (r * 2048 + fp[k] * LINE) / 8;
        s += big[i]; want += i * 3 + 1;
      }
    tfp = cycles() - t;
    if (s != want) return 4;
  }
  printf("footprint  %8lu cycles (2nd pass)\n", tfp);

  // 5. pointer chase (also a store per node, to mix writes in)
  t = cycles();
  struct node *p = &nodes[0];
  for (int i = 0; i < CHASE_NODES; i++) { p->pad[0] = i; p = p->next; }
  t = cycles() - t;
  printf("chase      %8lu cycles\n", t);
  if (p != &nodes[0]) return 5;

  printf("pf-microbench: PASS\n");
  return 0;
}
