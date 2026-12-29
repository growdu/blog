#include "postgres.h"
#include "fmgr.h"
#include "replication/logical.h"
#include "utils/builtins.h"
#include "utils/rel.h"
#include "commands/defrem.h"

PG_MODULE_MAGIC;

typedef struct {
    uint64 inserts, updates, deletes;
    Oid only;
} Counts;

static void
start_count(LogicalDecodingContext *ctx, OutputPluginOptions *opt, bool init)
{
    ListCell *lc;
    Counts *state = MemoryContextAllocZero(ctx->context, sizeof(Counts));

    opt->output_type = OUTPUT_PLUGIN_TEXTUAL_OUTPUT;
    ctx->output_plugin_private = state;
    foreach(lc, ctx->output_plugin_options)
    {
        DefElem *e = lfirst_node(DefElem, lc);

        if (strcmp(e->defname, "only_oid") != 0 || OidIsValid(state->only))
            elog(ERROR, "expected at most one only_oid option");
        state->only = DatumGetObjectId(DirectFunctionCall1(oidin,
                                      CStringGetDatum(defGetString(e))));
        if (!OidIsValid(state->only))
            elog(ERROR, "only_oid must be nonzero");
    }
}

static void
begin_count(LogicalDecodingContext *ctx, ReorderBufferTXN *txn)
{
    Counts *s = ctx->output_plugin_private;
    s->inserts = s->updates = s->deletes = 0;
}

static void
change_count(LogicalDecodingContext *ctx, ReorderBufferTXN *txn,
             Relation rel, ReorderBufferChange *change)
{
    Counts *s = ctx->output_plugin_private;
    if (OidIsValid(s->only) && s->only != RelationGetRelid(rel))
        return;
    switch (change->action)
    {
        case REORDER_BUFFER_CHANGE_INSERT: s->inserts++; break;
        case REORDER_BUFFER_CHANGE_UPDATE: s->updates++; break;
        case REORDER_BUFFER_CHANGE_DELETE: s->deletes++; break;
        default: break;
    }
}

static void
commit_count(LogicalDecodingContext *ctx, ReorderBufferTXN *txn, XLogRecPtr lsn)
{
    Counts *s = ctx->output_plugin_private;
    if (!(s->inserts || s->updates || s->deletes))
        return;
    OutputPluginPrepareWrite(ctx, true);
    appendStringInfo(ctx->out, "I=" UINT64_FORMAT " U=" UINT64_FORMAT " D=" UINT64_FORMAT,
                     s->inserts, s->updates, s->deletes);
    OutputPluginWrite(ctx, true);
}

void
_PG_output_plugin_init(OutputPluginCallbacks *cb)
{
    cb->startup_cb = start_count;
    cb->begin_cb = begin_count;
    cb->change_cb = change_count;
    cb->commit_cb = commit_count;
}
