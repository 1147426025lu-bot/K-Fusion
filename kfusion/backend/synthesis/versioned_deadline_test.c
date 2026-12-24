/* Check generated copy and reference paths with a synthetic late completion. */
#include <assert.h>
#include <stdlib.h>
#include "exchange.h"

int main(void)
{
    struct bus *s=calloc(1, sizeof(*s));
    assert(s);
    s->deadline=PERIOD;
    s->pending_generation[0]=1;
    s->pending_generation[1]=1;
    s->ready_ns[0]=PERIOD+1;
    s->ready_ns[1]=PERIOD+1;
    s->data_0[1][0]=123;
    s->data_1[1][0]=456;
    s->next[1]=1;
    publish(s, 1, 0);
    capture(s, 1, 0);
    assert(s->input_generation[0]==0 && s->input_generation[1]==0);
    assert(s->data_0[2][0]==0 && s->snapshot[1]==0);

    /* Advancing the clock alone must never publish a stale missed version. */
    s->deadline+=PERIOD;
    publish(s, 2, 0);
    assert(s->visible_generation[0]==0 && s->visible_generation[1]==0);

    s->pending_generation[0]=2;
    s->pending_generation[1]=2;
    s->ready_ns[0]=2*PERIOD;
    s->ready_ns[1]=2*PERIOD;
    publish(s, 2, 0);
    capture(s, 2, 0);
    assert(s->input_generation[0]==2 && s->input_generation[1]==2);
    assert(s->data_0[2][0]==123 && s->snapshot[1]==1 && s->data_1[1][0]==456);
    free(s);
    return 0;
}
