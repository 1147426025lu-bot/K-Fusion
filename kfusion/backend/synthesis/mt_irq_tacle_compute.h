/* SPDX-License-Identifier: GPL-2.0 */
#define main tacle_binarysearch_entry
#include "binarysearch.c"
#undef main

#define main tacle_cover_entry
#include "cover.c"
#undef main

#define main tacle_insertsort_entry
#include "insertsort.c"
#undef main

#define main tacle_bitonic_entry
#include "bitonic.c"
#undef main

#define main tacle_bsort_entry
#include "bsort.c"
#undef main

static u32 bench_errors[NCELLS];

static u32 sequence_us(u32 period_us)
{
    return div_u64(active_frame->release - epoch, period_us * 1000U);
}

static void publish_digest(unsigned int job, u32 upstream, u32 sequence, int result)
{
    u32 digest = (upstream * 1664525U + 1013904223U) ^
                 ((u32)result * 65537U) ^ sequence;
    MT_CELL_PUBLISH(job, digest);
}

static void run_binarysearch(void)
{
    u32 upstream, sequence = sequence_us(1000);
    int result;
    bool search_hit;

    MT_CELL_READ(bsort_cell, "bsort", upstream);
    search_hit = (upstream ^ sequence) & 1;
    binarysearch_init();
    /* Entry 7 is the initial midpoint of the upstream 15-element benchmark. */
    result = binarysearch_binary_search(search_hit ? binarysearch_data[7].key : 8);
    if (result != (search_hit ? binarysearch_data[7].value : -1))
        bench_errors[binarysearch_cell]++;
    publish_digest(binarysearch_cell, upstream, sequence, result);
}

static void run_cover(void)
{
    u32 upstream, sequence = sequence_us(5000);
    int seed;

    MT_CELL_READ(binarysearch_cell, "binarysearch", upstream);
    seed = (upstream ^ sequence) & 31;
    cover_init();
    cover_cnt = seed;
    cover_main();
    if (cover_cnt != 180 + seed)
        bench_errors[cover_cell]++;
    publish_digest(cover_cell, upstream, sequence, cover_cnt);
}

static void run_insertsort(void)
{
    u32 upstream, sequence = sequence_us(10000);
    unsigned int i, index;
    int checksum = 0;
    bool ok;

    MT_CELL_READ(cover_cell, "cover", upstream);
    insertsort_init();
    /* Move an input element while keeping the zero sentinel at index zero. */
    index = 1 + ((upstream ^ sequence) % 10);
    swap(insertsort_a[1], insertsort_a[index]);
    insertsort_main();
    ok = !insertsort_return() && insertsort_a[0] == 0;
    for (i = 1; i < ARRAY_SIZE(insertsort_a); i++) {
        ok &= insertsort_a[i] == i + 1;
        checksum += i * insertsort_a[i];
    }
    if (!ok)
        bench_errors[insertsort_cell]++;
    publish_digest(insertsort_cell, upstream, sequence, checksum);
}

static void run_bitonic(void)
{
    u32 upstream, sequence = sequence_us(20000);
    unsigned int i, index;
    int checksum = 0;
    bool ok;

    MT_CELL_READ(insertsort_cell, "insertsort", upstream);
    bitonic_init();
    index = (upstream ^ sequence) % ARRAY_SIZE(bitonic_a);
    swap(bitonic_a[0], bitonic_a[index]);
    bitonic_main();
    ok = !bitonic_return();
    for (i = 0; i < ARRAY_SIZE(bitonic_a); i++) {
        ok &= bitonic_a[i] == i + 1;
        checksum += (i + 1) * bitonic_a[i];
    }
    if (!ok)
        bench_errors[bitonic_cell]++;
    publish_digest(bitonic_cell, upstream, sequence, checksum);
}

static void run_bsort(void)
{
    u32 upstream, sequence = sequence_us(500000);
    unsigned int i, index;
    int checksum = 0;
    bool ok;

    MT_CELL_READ(bitonic_cell, "bitonic", upstream);
    bsort_init();
    index = (upstream ^ sequence) % ARRAY_SIZE(bsort_Array);
    swap(bsort_Array[0], bsort_Array[index]);
    bsort_main();
    ok = !bsort_return();
    for (i = 0; i < ARRAY_SIZE(bsort_Array); i++) {
        ok &= bsort_Array[i] == (int)i - bsort_SIZE;
        checksum += (int)(i + 1) * bsort_Array[i];
    }
    if (!ok)
        bench_errors[bsort_cell]++;
    publish_digest(bsort_cell, upstream, sequence, checksum);
}
