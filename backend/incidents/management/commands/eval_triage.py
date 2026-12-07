"""`make eval-triage`: run the triage fallback's eval set and gate it against the baseline (ADR-075)."""
import json

from django.core.management.base import BaseCommand, CommandError

from incidents import triage_eval


class Command(BaseCommand):
    help = "Score the triage AI fallback on the synthetic eval set and compare with the stored baseline."

    def add_arguments(self, parser):
        parser.add_argument("--runs", type=int, default=triage_eval.RUNS, help="runs per case (default 3)")
        parser.add_argument("--update-baseline", action="store_true",
                            help="record this run as the baseline (a new model, prompt or case set)")

    def handle(self, *args, **options):
        def progress(outcome):
            mark = "F"
            if outcome["broke"]:
                mark = "x"
            elif outcome["ok"]:
                mark = "."
            self.stdout.write(mark, ending="")
            self.stdout.flush()

        report = triage_eval.run(runs=options["runs"], progress=progress)
        self.stdout.write("")
        self.stdout.write(json.dumps({k: v for k, v in report.items() if not k.endswith("sha256")}, indent=2))
        baseline = triage_eval.load_baseline()
        if options["update_baseline"]:
            triage_eval.save_baseline(report)
            self.stdout.write(self.style.SUCCESS(f"Baseline recorded: {triage_eval.baseline_path()}"))
            return
        reasons = triage_eval.gate(report, baseline)
        if reasons:
            raise CommandError("Triage eval gate FAILED:\n  " + "\n  ".join(reasons))
        self.stdout.write(self.style.SUCCESS(
            f"Triage eval gate passed: {report['full_match']:.0%} full match "
            f"(baseline {baseline['full_match']:.0%}, margin {triage_eval.MARGIN:.0%}), "
            f"{report['contract_breaks']} contract break(s)."))
