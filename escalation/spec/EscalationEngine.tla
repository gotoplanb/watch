------------------------------ MODULE EscalationEngine ------------------------------
(***************************************************************************)
(* The cloud escalation engine for one case (ADR-001/007/010, F-084).      *)
(*                                                                         *)
(* Models the design, not the Python: the Step Functions execution         *)
(* (statemachine.asl.json), the record_token and commit Lambdas, the API's *)
(* act() over views of the case that may be stale, and SLA timeouts. TLC   *)
(* explores every interleaving and checks the invariants and the liveness  *)
(* property below. Run it with `make verify-engine`.                       *)
(*                                                                         *)
(* The guard constants switch each defence on or off, so TLC can show what *)
(* each one prevents: set one FALSE in EscalationEngine.cfg and TLC prints *)
(* the shortest trace that breaks something.                               *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    FromTierGuard,     \* services.escalate/resolve ignore a case that left `from_tier`
    MonotonicRecord,   \* record_tier_token never moves a case back a tier
    CommitRetry,       \* the commit Lambda may run twice for one commit (an ASL Retry or redelivery)
    OrphanResolve      \* a person can resolve a case whose execution has ended without resolving it

Tiers == <<"T1", "T2", "T3">>
Rank(t) == CHOOSE i \in 1..3 : Tiers[i] = t
Up(t) == Tiers[Rank(t) + 1]
NoToken == 0
MaxToken == 4                     \* one token per tier wait, so 3 are ever issued

VARIABLES
    sfn,       \* the execution: which state, and for a commit what it commits from where
    db,        \* the Case row: stage, current_tier, current_task_token
    pending,   \* record_token invocations started by a wait but not yet run
    views,     \* what people have loaded (and may act on after it goes stale)
    entered,   \* tiers entered by escalate commits, in order (the Transition rows)
    resolves,  \* resolve commits that changed the case
    nextToken

vars == <<sfn, db, pending, views, entered, resolves, nextToken>>

SfnStates == {"wait", "commit", "succeeded", "failed"}
Actions == {"escalate", "resolve"}
Stages == {"incident", "closed"}
TokenIds == 0..MaxToken
Record == [tier: {"T1", "T2", "T3"}, token: TokenIds]
View == [tier: {"T1", "T2", "T3"}, token: TokenIds, stage: Stages]

TypeOK ==
    /\ sfn \in [state: SfnStates, tier: {"T1", "T2", "T3"}, token: TokenIds,
                action: Actions, from: {"T1", "T2", "T3"}, runs: 0..2]
    /\ db \in [stage: Stages, tier: {"T1", "T2", "T3"}, token: TokenIds]
    /\ pending \subseteq Record
    /\ views \subseteq View
    /\ resolves \in 0..2
    /\ nextToken \in 1..MaxToken

-----------------------------------------------------------------------------
(* Promotion started the execution at T1_Wait; its record_token is on its way. *)
Init ==
    /\ sfn = [state |-> "wait", tier |-> "T1", token |-> 1, action |-> "escalate", from |-> "T1", runs |-> 0]
    /\ db = [stage |-> "incident", tier |-> "T1", token |-> NoToken]
    /\ pending = {[tier |-> "T1", token |-> 1]}
    /\ views = {}
    /\ entered = <<>>
    /\ resolves = 0
    /\ nextToken = 2

(* services.escalate: one tier up, clears the token (record_token stores the next). *)
EscalateRow(from) ==
    IF db.stage = "incident" /\ db.tier # "T3" /\ (~FromTierGuard \/ db.tier = from)
    THEN /\ db' = [db EXCEPT !.tier = Up(db.tier), !.token = NoToken]
         /\ entered' = Append(entered, Up(db.tier))
         /\ UNCHANGED resolves
    ELSE UNCHANGED <<db, entered, resolves>>

(* services.resolve: ends the incident stage, clears the token. *)
ResolveRow(from) ==
    IF db.stage = "incident" /\ (~FromTierGuard \/ db.tier = from)
    THEN /\ db' = [db EXCEPT !.stage = "closed", !.token = NoToken]
         /\ resolves' = resolves + 1
         /\ UNCHANGED entered
    ELSE UNCHANGED <<db, entered, resolves>>

-----------------------------------------------------------------------------
(* The record_token Lambda runs, possibly late: services.record_tier_token. *)
RecordToken ==
    \E r \in pending :
        /\ pending' = pending \ {r}
        /\ IF db.stage = "incident" /\ ~(MonotonicRecord /\ Rank(r.tier) < Rank(db.tier))
           THEN db' = [db EXCEPT !.tier = r.tier, !.token = r.token]
           ELSE UNCHANGED db
        /\ UNCHANGED <<sfn, views, entered, resolves, nextToken>>

(* Someone loads the case. *)
Look ==
    /\ views' = views \cup {[tier |-> db.tier, token |-> db.token, stage |-> db.stage]}
    /\ UNCHANGED <<sfn, db, pending, entered, resolves, nextToken>>

(* act(view, action) in the cloud: SendTaskSuccess with the view's token. Step Functions accepts
   it only from the task waiting on that token; otherwise the call is refused (TaskDoesNotExist,
   TaskTimedOut, InvalidToken, or no token stored) and act() answers 409. *)
Act(v, a) ==
    /\ v.stage = "incident"
    /\ IF v.token # NoToken /\ sfn.state = "wait" /\ sfn.token = v.token
       THEN /\ sfn' = IF a = "escalate" /\ sfn.tier = "T3"
                      THEN [sfn EXCEPT !.state = "failed"]          \* T3_Choice default: EscalationExhausted
                      ELSE [sfn EXCEPT !.state = "commit", !.action = a, !.from = sfn.tier, !.runs = 0]
            /\ UNCHANGED <<db, entered, resolves>>
       ELSE IF OrphanResolve /\ a = "resolve" /\ sfn.state = "failed"
            THEN /\ ResolveRow(v.tier)                               \* the API resolves; no execution holds it
                 /\ UNCHANGED sfn
            ELSE UNCHANGED <<sfn, db, entered, resolves>>             \* refused
    /\ UNCHANGED <<pending, views, nextToken>>

ActOnAView == \E v \in views, a \in Actions : Act(v, a)

(* The tier's SLA expires: States.Timeout. Below T3 an auto-escalate commit; at T3 the execution fails. *)
Timeout ==
    /\ sfn.state = "wait"
    /\ sfn' = IF sfn.tier = "T3"
              THEN [sfn EXCEPT !.state = "failed"]
              ELSE [sfn EXCEPT !.state = "commit", !.action = "escalate", !.from = sfn.tier, !.runs = 0]
    /\ UNCHANGED <<db, pending, views, entered, resolves, nextToken>>

(* The commit Lambda runs (the single writer while the execution lives). With CommitRetry it
   may run a second time for the same commit before the execution moves on. *)
CommitRun ==
    /\ sfn.state = "commit"
    /\ sfn.runs < (IF CommitRetry THEN 2 ELSE 1)
    /\ sfn' = [sfn EXCEPT !.runs = sfn.runs + 1]
    /\ IF sfn.action = "escalate" THEN EscalateRow(sfn.from) ELSE ResolveRow(sfn.from)
    /\ UNCHANGED <<pending, views, nextToken>>

(* The commit returns and the execution moves on: Resolved, or the next tier's wait, which
   issues a new token and starts its record_token. *)
CommitReturn ==
    /\ sfn.state = "commit"
    /\ sfn.runs > 0
    /\ IF sfn.action = "resolve"
       THEN /\ sfn' = [sfn EXCEPT !.state = "succeeded"]
            /\ UNCHANGED <<pending, nextToken>>
       ELSE /\ sfn' = [sfn EXCEPT !.state = "wait", !.tier = Up(sfn.from), !.token = nextToken, !.runs = 0]
            /\ pending' = pending \cup {[tier |-> Up(sfn.from), token |-> nextToken]}
            /\ nextToken' = nextToken + 1
    /\ UNCHANGED <<db, views, entered, resolves>>

(* A person resolves from what the case shows right now. *)
FreshResolve == Act([tier |-> db.tier, token |-> db.token, stage |-> db.stage], "resolve")

Next == RecordToken \/ Look \/ ActOnAView \/ Timeout \/ CommitRun \/ CommitReturn

(* The engine's own steps always happen eventually; people eventually resolve a case they can. *)
Fairness ==
    /\ WF_vars(RecordToken) /\ WF_vars(CommitRun) /\ WF_vars(CommitReturn) /\ WF_vars(Timeout)
    /\ SF_vars(FreshResolve)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Safety *)

(* Tiers are entered once each, in order: never T1 -> T3. *)
TiersInOrder == entered = SubSeq(<<"T2", "T3">>, 1, Len(entered))

(* A case is resolved once. *)
ResolvedOnce == resolves <= 1

(* After a resolve nothing is waiting to auto-escalate it: no zombie timer. *)
NoZombieTimer == db.stage = "closed" => sfn.state # "wait"

(* While the execution waits on a tier and the row holds its token, the row is at that tier. *)
RowFollowsEngine ==
    (sfn.state = "wait" /\ db.stage = "incident" /\ db.token = sfn.token) => db.tier = sfn.tier

(* The row never shows a tier the engine hasn't reached. *)
RowNeverAhead == db.stage = "incident" /\ sfn.state \in {"wait", "commit"} => Rank(db.tier) <= Rank(sfn.tier) + (IF sfn.state = "commit" THEN 1 ELSE 0)

(* A tier's record_token only ever follows its escalate commit: never ahead of the row. *)
PendingNeverAhead == db.stage = "incident" => \A r \in pending : Rank(r.tier) <= Rank(db.tier)

(* The current tier never goes backwards. *)
TierNeverBack == [][Rank(db'.tier) >= Rank(db.tier)]_db

(* Liveness: every incident ends closed. *)
EveryIncidentCloses == <>(db.stage = "closed")
=============================================================================
