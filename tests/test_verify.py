import pytest

from evidencepulse.domain import Condition, Described, Metric, Result, Setting, Unit
from evidencepulse.verify import verify_result

DESCRIPTIVE = [
    "study_type",
    "system_version",
    "dataset",
    "validation_method",
    "population",
    "sample_size",
    "reference_standard",
    "limitations",
]


def result(**fields) -> Result:
    base = dict(
        system="RetinaCheck",
        condition="not_stated",
        setting="not_stated",
        threshold="not_stated",
        unit="not_stated",
        category_quotes={},
    )
    return Result(**{**base, **fields})


def check_metric(source, value, quote=None, **extra):
    """The verified sensitivity (or None) and the rejected field names."""
    metric = Metric(value=value, quote=source if quote is None else quote, **extra)
    checked, rejections = verify_result(result(sensitivity=metric), source)
    return checked.sensitivity, [r.field for r in rejections]


def check_category(field, claimed, source, quote=None):
    """The category left after checking, and the rejected field names."""
    quote = source if quote is None else quote
    given = result(**{field: claimed}, category_quotes={field: quote})
    checked, rejections = verify_result(given, source)
    kept = getattr(checked, field)
    assert (field in checked.category_quotes) == (kept != "not_stated")
    return kept, [r.field for r in rejections]


# --- Review Focus 1: number formats ---


@pytest.mark.parametrize(
    "number",
    ["87%", "87.0 %", "87·0%", "0.87", "0·87", "87.00%", "87 percent", "87 per cent"],
)
def test_number_formats(number):
    metric, rejected = check_metric(f"Sensitivity was {number} overall.", 0.87)
    assert metric is not None and metric.value == 0.87
    assert rejected == []


@pytest.mark.parametrize(
    "number",
    [
        "187",
        "187%",
        "87.4",
        "87.4%",
        "0.874",
        "10.87",
        "870%",
        "8.7%",
        "0.87%",  # a percentage below one
        "87",  # a bare integer is not a percentage
        "87 patients",
        "87,0%",  # decimal comma
        "87,4%",
        "0,87",
        "1,087%",
        ".87",
        ".87%",
        "87 .0%",
        "-0.87",
        "−87%",
        "- 87%",
        "+87%",
        "±0.87",
        "<0.87",
        "≥87%",
        "X87%",
        "NCT0.87",
        "v0.87",
        "ResNet-87%",
        "0.87b",
        "0.87.1",
        "1 0.87",
    ],
)
def test_other_numbers_do_not_verify(number):
    metric, rejected = check_metric(f"Sensitivity was {number} overall.", 0.87)
    assert metric is None
    assert rejected == ["sensitivity"]


@pytest.mark.parametrize(
    ("source", "quote"),
    [
        ("Sensitivity was 187% overall.", "87% overall."),
        ("Sensitivity was 10.87 overall.", "87 overall."),
        ("Sensitivity was 0.874 overall.", "Sensitivity was 0.87"),
        ("Sensitivity was 87.4% overall.", "Sensitivity was 87"),
        ("Sensitivity change was -0.87 overall.", "0.87 overall."),
        ("Sensitivity of model X0.87 here.", "0.87 here."),
        ("Sensitivity was 0.87% overall.", "Sensitivity was 0.87"),
    ],
)
def test_a_quote_cannot_cut_a_number(source, quote):
    assert check_metric(source, 0.87, quote)[0] is None


@pytest.mark.parametrize(
    "source",
    [
        "Sensitivity was 80% (95% CI 70-85).",
        "Sensitivity was 80% (95%CI 70-85).",
        "Sensitivity was 80% (95% confidence interval 70-85).",
        "Sensitivity was 80% (95% Wilson CI 70-85).",
        "Sensitivity was 80% (CI 95%: 70-85).",
    ],
)
def test_confidence_level_is_not_a_metric(source):
    assert check_metric(source, 0.95)[0] is None
    assert check_metric(source, 0.80)[0] is not None


@pytest.mark.parametrize(
    "source",
    ["Sensitivity ranged 82-91%.", "Sensitivity ranged from 82% to 91%."],
)
def test_range_endpoint_is_not_a_point_value(source):
    assert check_metric(source, 0.82)[0] is None
    assert check_metric(source, 0.91)[0] is None


# --- quotes ---


def test_quote_must_exist():
    source = "The sensitivity\n  was 87%\tin primary care."
    assert check_metric(source, 0.87, "sensitivity was 87% in primary care.")[0]
    metric, rejected = check_metric(source, 0.87, "sensitivity reached 87%")
    assert metric is None
    assert rejected == ["sensitivity"]


@pytest.mark.parametrize("quote", ["", "  \n ", "SENSITIVITY WAS 87%", "ensitivity was 87%"])
def test_empty_altered_or_mid_word_quote_fails(quote):
    assert check_metric("Sensitivity was 87%.", 0.87, quote)[0] is None


def test_number_must_be_in_quote():
    source = "Sensitivity was 87%. Specificity was 91%."
    metric, rejected = check_metric(source, 0.91, "Sensitivity was 87%.")
    assert metric is None
    assert rejected == ["sensitivity"]


def test_specificity_is_checked_too():
    source = "Sensitivity was 87%. Specificity was 91%."
    given = result(
        sensitivity=Metric(value=0.87, quote="Sensitivity was 87%."),
        specificity=Metric(value=0.99, quote="Specificity was 91%."),
    )
    checked, rejections = verify_result(given, source)
    assert checked.sensitivity == given.sensitivity
    assert checked.specificity is None
    assert [r.field for r in rejections] == ["specificity"]
    assert rejections[0].reason
    assert given.specificity is not None  # the input is left alone


# --- intervals and counts ---

INTERVAL_FIELDS = ["sensitivity.ci_low", "sensitivity.ci_high"]
COUNT_FIELDS = ["sensitivity.successes", "sensitivity.total"]


def test_interval_and_counts_need_quote():
    source = "Sensitivity was 87%. Elsewhere: 95% CI 82-91; 87/100 eyes."
    metric, rejected = check_metric(
        source,
        0.87,
        "Sensitivity was 87%.",
        ci_low=0.82,
        ci_high=0.91,
        successes=87,
        total=100,
    )
    assert metric.value == 0.87
    assert (metric.ci_low, metric.ci_high, metric.successes, metric.total) == (
        None,
        None,
        None,
        None,
    )
    assert rejected == INTERVAL_FIELDS + COUNT_FIELDS


@pytest.mark.parametrize(
    "interval",
    [
        "95% CI 82-91",
        "95% CI, 82.0%-91.0%",
        "95% CI: 82 to 91%",
        "95%CI 0.82–0.91",
        "95% CI [0·82, 0·91]",
        "95% confidence interval [CI], 82.0% to 91.0%",
        "CI 95%: 82% - 91%",
    ],
)
def test_interval_in_quote_is_kept(interval):
    source = f"Sensitivity was 87% ({interval})."
    metric, rejected = check_metric(source, 0.87, ci_low=0.82, ci_high=0.91)
    assert (metric.ci_low, metric.ci_high) == (0.82, 0.91)
    assert rejected == []


@pytest.mark.parametrize(
    "tail",
    [
        "(95% CI 82-93)",  # one bound differs
        "(90% CI 82-91)",
        "(99% confidence interval [CI] 82-91)",
        "(range 82-91)",  # not called a confidence interval
        "(95% CI) in 82 eyes and 91 patients",  # not written as an interval
        "(95% CI -82 to 91)",
        "(95% CI 182-191)",
        "(95% CI 82,0-91,0)",
    ],
)
def test_unsupported_interval_is_dropped(tail):
    source = f"Sensitivity was 87% {tail}."
    metric, rejected = check_metric(source, 0.87, ci_low=0.82, ci_high=0.91)
    assert metric.value == 0.87
    assert (metric.ci_low, metric.ci_high) == (None, None)
    assert rejected == INTERVAL_FIELDS


def test_half_an_interval_is_dropped():
    source = "Sensitivity was 87% (95% CI 82-91)."
    metric, rejected = check_metric(source, 0.87, ci_high=0.91)
    assert metric.ci_high is None
    assert rejected == ["sensitivity.ci_high"]


@pytest.mark.parametrize(
    ("counts", "successes", "total"),
    [
        ("87/100", 87, 100),
        ("87 of 100", 87, 100),
        ("87 out of the 100", 87, 100),
        ("1,044 of 1,200", 1044, 1200),
    ],
)
def test_counts_in_quote_are_kept(counts, successes, total):
    source = f"Sensitivity was 87% ({counts} eyes)."
    metric, rejected = check_metric(source, 0.87, successes=successes, total=total)
    assert (metric.successes, metric.total) == (successes, total)
    assert rejected == []


@pytest.mark.parametrize(
    ("counts", "successes", "total"),
    [
        ("87 of 1000", 87, 100),
        ("187/100", 87, 100),
        ("87 patients and 100 eyes", 87, 100),  # not written as a pair
        ("87 of 1 000", 87, 1),
        ("45/50", 45, 50),  # real counts that give 90%, not 87%
        ("100/87", 100, 87),
    ],
)
def test_unsupported_counts_are_dropped(counts, successes, total):
    source = f"Sensitivity was 87% ({counts})."
    metric, rejected = check_metric(source, 0.87, successes=successes, total=total)
    assert metric.value == 0.87
    assert (metric.successes, metric.total) == (None, None)
    assert rejected == COUNT_FIELDS


# --- categories ---


def test_category_phrases():
    used = "We used the predefined manufacturer threshold."
    assert check_category(
        "threshold", "manufacturer_default", used, "predefined manufacturer threshold"
    ) == ("manufacturer_default", [])
    assert check_category(
        "threshold", "manufacturer_default", "The sample size was 900 patients."
    ) == ("not_stated", ["threshold"])
    assert check_category("unit", Unit.PATIENT, "A per-patient analysis was done.") == (
        Unit.PATIENT,
        [],
    )
    assert check_category("unit", Unit.PATIENT, "A per-eye analysis was done.") == (
        Unit.NOT_STATED,
        ["unit"],
    )


@pytest.mark.parametrize(
    "source",
    [
        "Images were graded at the manufacturer's default threshold.",
        "The manufacturer’s preset operating point was applied.",
        "Using the threshold recommended by the manufacturer, sensitivity was 87%.",
        "The system was run with the default cut-off set by the vendor.",
    ],
)
def test_manufacturer_default_wording(source):
    assert check_category("threshold", "manufacturer_default", source)[0] == (
        "manufacturer_default"
    )


@pytest.mark.parametrize(
    "source",
    [
        "The manufacturer funded the study of sample size.",
        "The manufacturer threshold is proprietary.",
        "The default threshold was used.",  # whose default is not said
        "We did not use the manufacturer's default threshold.",
        "A custom cut-off was used instead of the manufacturer threshold.",
        "Performance at the manufacturer threshold should be studied.",
        "We used a modified manufacturer threshold.",
        "The threshold was optimised from the one used with the manufacturer default threshold.",
    ],
)
def test_manufacturer_default_rejected(source):
    assert check_category("threshold", "manufacturer_default", source) == (
        "not_stated",
        ["threshold"],
    )


@pytest.mark.parametrize(
    ("field", "claimed", "source", "quote"),
    [
        (
            "threshold",
            "manufacturer_default",
            "We did not use the predefined manufacturer threshold.",
            "use the predefined manufacturer threshold",
        ),
        (
            "unit",
            "patient",
            "It was not possible to do a per-patient analysis.",
            "per-patient analysis",
        ),
        (
            "unit",
            "patient",
            "Both per-eye and per-patient analysis were done.",
            "per-patient analysis",
        ),
    ],
)
def test_a_trimmed_quote_cannot_hide_its_sentence(field, claimed, source, quote):
    assert check_category(field, claimed, source, quote)[0] == "not_stated"


def test_other_sentences_do_not_spoil_a_claim():
    source = (
        "Dilation was not used. We used the manufacturer threshold. "
        "Results should be confirmed."
    )
    assert check_category(
        "threshold", "manufacturer_default", source, "used the manufacturer threshold."
    ) == ("manufacturer_default", [])


@pytest.mark.parametrize(
    ("claimed", "source"),
    [
        ("custom:0.35", "A threshold of 0.35 was used."),
        ("custom:0.35", "The cut-off was set at 0·35."),
        ("custom:0.35", "Using the 0.35 operating point, sensitivity was 87%."),
        ("custom:50%", "A referral threshold of 50% was applied."),
    ],
)
def test_custom_threshold_wording(claimed, source):
    assert check_category("threshold", claimed, source) == (claimed, [])


@pytest.mark.parametrize(
    ("claimed", "source"),
    [
        ("custom:0.35", "A threshold of 0.355 was used."),
        ("custom:0.3", "A threshold of 0.35 was used."),
        ("custom:50", "A threshold of 50% was used."),
        ("custom:0.35", "A threshold was used and the kappa was 0.35."),
        ("custom:0.35", "The sensitivity was 0.35 at this site."),
        ("custom:0.35", "Others proposed that a threshold of 0.35 be used."),
        ("custom:0.35", "A threshold of 0.35 was not used."),
    ],
)
def test_custom_threshold_rejected(claimed, source):
    assert check_category("threshold", claimed, source) == (
        "not_stated",
        ["threshold"],
    )


@pytest.mark.parametrize(
    ("claimed", "source"),
    [
        ("patient", "Patient-level sensitivity was 87%."),
        ("patient", "Analysis was performed per participant."),
        ("patient", "The unit of analysis was the patient."),
        ("eye", "Per-eye analysis showed a sensitivity of 87%."),
        ("eye", "Accuracy was assessed at the eye level."),
        ("image", "Image-level performance is reported."),
        ("image", "Results are given on a per-image basis."),
    ],
)
def test_unit_wording(claimed, source):
    assert check_category("unit", claimed, source) == (claimed, [])


@pytest.mark.parametrize(
    ("claimed", "source"),
    [
        ("patient", "We enrolled 900 patients."),
        ("patient", "Two images per patient were captured."),
        ("eye", "Two photographs were taken per eye."),
        ("image", "The system performs image-based analysis of the retina."),
        ("image", "Per-patient analysis was performed."),
        ("eye", "Per-eye analysis was not performed."),
    ],
)
def test_unit_rejected(claimed, source):
    assert check_category("unit", claimed, source) == ("not_stated", ["unit"])


@pytest.mark.parametrize(
    ("field", "claimed"),
    [("condition", Condition.REFERABLE_DR), ("setting", Setting.PRIMARY_CARE)],
)
def test_condition_setting_need_real_quote(field, claimed):
    source = "Referable retinopathy was assessed in primary care."
    assert check_category(field, claimed, source) == (claimed, [])
    assert check_category(field, claimed, source, "assessed at a family clinic") == (
        "not_stated",
        [field],
    )


@pytest.mark.parametrize(
    ("field", "claimed"),
    [
        ("condition", "any_dr"),
        ("setting", "eye_clinic"),
        ("threshold", "manufacturer_default"),
        ("unit", "eye"),
    ],
)
def test_category_without_a_quote_becomes_not_stated(field, claimed):
    checked, rejections = verify_result(result(**{field: claimed}), "Any text.")
    assert getattr(checked, field) == "not_stated"
    assert [r.field for r in rejections] == [field]


def test_not_stated_is_not_a_rejection():
    given = result(category_quotes={"unit": "invented", "other": "invented"})
    checked, rejections = verify_result(given, "Any text.")
    assert rejections == []
    assert checked.category_quotes == {}


# --- descriptive fields ---


@pytest.mark.parametrize("field", DESCRIPTIVE)
def test_descriptive_fields_need_real_quote(field):
    source = "A prospective study of 900 adults."
    real = Described(value="900", quote="prospective study of 900 adults")
    checked, rejections = verify_result(result(**{field: real}), source)
    assert getattr(checked, field) == real
    assert rejections == []

    invented = Described(value="900", quote="retrospective study of 900 adults")
    checked, rejections = verify_result(result(**{field: invented}), source)
    assert getattr(checked, field) is None
    assert [r.field for r in rejections] == [field]


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("1,200", True),
        ("1200 eyes from 640 patients", True),
        ("900", False),
        ("1200 eyes from 650 patients", False),
        ("many", False),
    ],
)
def test_sample_size_number_must_be_in_quote(value, kept):
    source = "We analysed 1,200 eyes from 640 patients."
    given = result(sample_size=Described(value=value, quote=source))
    checked, rejections = verify_result(given, source)
    assert (checked.sample_size is not None) == kept
    assert [r.field for r in rejections] == ([] if kept else ["sample_size"])


# --- edge cases ---


def test_a_realistic_abstract_sentence_verifies_in_full():
    source = (
        "RESULTS: Using non-mydriatic images at the manufacturer's default "
        "operating point, per-patient sensitivity was 87.2% (95% CI, 81.8%-91.2%; "
        "157/180) and specificity was 90.7% (95% CI, 88.3-92.7)."
    )
    given = result(
        threshold="manufacturer_default",
        unit="patient",
        category_quotes={
            "threshold": "at the manufacturer's default operating point",
            "unit": "per-patient sensitivity",
        },
        sensitivity=Metric(
            value=0.872,
            ci_low=0.818,
            ci_high=0.912,
            successes=157,
            total=180,
            quote="sensitivity was 87.2% (95% CI, 81.8%-91.2%; 157/180)",
        ),
        specificity=Metric(
            value=0.907,
            ci_low=0.883,
            ci_high=0.927,
            quote="specificity was 90.7% (95% CI, 88.3-92.7)",
        ),
    )
    checked, rejections = verify_result(given, source)
    assert rejections == []
    assert checked == given


def test_float_rounding_noise_is_not_a_mismatch():
    assert check_metric("Sensitivity was 57.1%.", 57.1 / 100 + 1e-16)[0]


@pytest.mark.parametrize("number", ["0.87 percentage points", "0.87-point"])
def test_a_difference_is_not_a_metric(number):
    assert check_metric(f"Sensitivity rose by {number}.", 0.87)[0] is None


def test_a_quote_of_punctuation_supports_nothing():
    assert check_category("setting", "eye_clinic", "Seen here.", ".") == (
        "not_stated",
        ["setting"],
    )


@pytest.mark.parametrize(
    "source",
    [
        "The camera was set to the manufacturer default threshold.",
        "Nonmydriatic photographs were read using the manufacturer threshold.",
    ],
)
def test_more_manufacturer_default_wording(source):
    assert check_category("threshold", "manufacturer_default", source)[0] == (
        "manufacturer_default"
    )


@pytest.mark.parametrize(
    "source",
    [
        "We failed to reach the target using the manufacturer threshold.",
        "Sites were unable to work with the manufacturer threshold.",
        "A non-default cut-off replaced the one used with the manufacturer threshold.",
    ],
)
def test_more_manufacturer_default_rejections(source):
    assert check_category("threshold", "manufacturer_default", source)[0] == (
        "not_stated"
    )


# --- which metric a number, interval or pair of counts belongs to ---

OWN = {"sensitivity": 0.872, "specificity": 0.907}
OWN_CI = {"sensitivity": (0.818, 0.912), "specificity": (0.883, 0.927)}
OTHER = {"sensitivity": "specificity", "specificity": "sensitivity"}
EACH_WITH_ITS_INTERVAL = (
    "sensitivity was 87.2% (95% CI, 81.8-91.2) and specificity 90.7% "
    "(95% CI, 88.3-92.7)"
)
PAIRED = (
    "Sensitivity and specificity were 87.2% and 90.7% "
    "(95% CI 81.8-91.2 and 88.3-92.7)."
)


def check_named(name, source, value, quote=None, **extra):
    metric = Metric(value=value, quote=source if quote is None else quote, **extra)
    checked, rejections = verify_result(result(**{name: metric}), source)
    return getattr(checked, name), [r.field for r in rejections]


def test_both_metrics_verify_with_their_own_intervals():
    metrics = {
        name: Metric(
            value=OWN[name],
            ci_low=OWN_CI[name][0],
            ci_high=OWN_CI[name][1],
            quote=EACH_WITH_ITS_INTERVAL,
        )
        for name in OWN
    }
    given = result(**metrics)
    checked, rejections = verify_result(given, EACH_WITH_ITS_INTERVAL)
    assert rejections == []
    assert checked == given


@pytest.mark.parametrize(
    "source",
    [
        EACH_WITH_ITS_INTERVAL,
        PAIRED,
        "Sensitivity and specificity were 87.2% (95% CI 81.8-91.2) and 90.7% "
        "(95% CI 88.3-92.7), respectively.",
        "Sensitivity/specificity: 87.2%/90.7% (95% CI, 81.8-91.2 and 88.3-92.7).",
        "We found 87.2% sensitivity (95% CI 81.8-91.2) and 90.7% specificity "
        "(95% CI 88.3-92.7).",
    ],
)
@pytest.mark.parametrize("name", list(OWN))
def test_an_interval_belongs_to_one_metric(source, name):
    low, high = OWN_CI[name]
    metric, rejected = check_named(name, source, OWN[name], ci_low=low, ci_high=high)
    assert (metric.ci_low, metric.ci_high, rejected) == (low, high, [])

    low, high = OWN_CI[OTHER[name]]
    metric, rejected = check_named(name, source, OWN[name], ci_low=low, ci_high=high)
    assert (metric.value, metric.ci_low, metric.ci_high) == (OWN[name], None, None)
    assert rejected == [f"{name}.ci_low", f"{name}.ci_high"]


@pytest.mark.parametrize(
    "source",
    [
        "Sensitivity and specificity were 87.2% and 90.7% (95% CI 88.3-92.7).",
        "Sensitivity was 87.2%, specificity 90.7% (95% CI 88.3-92.7).",
        "Sensitivity was 87.2% and the AUC 0.95 (95% CI 88.3-92.7).",
    ],
)
def test_an_interval_of_unclear_or_other_ownership_is_dropped(source):
    metric, rejected = check_named(
        "sensitivity", source, 0.872, ci_low=0.883, ci_high=0.927
    )
    assert (metric.ci_low, metric.ci_high) == (None, None)
    assert rejected == ["sensitivity.ci_low", "sensitivity.ci_high"]


# Both pairs give both values to within rounding, so only position tells them apart.
CLOSE = {"sensitivity": (0.9, (90, 100)), "specificity": (0.902, (415, 460))}


@pytest.mark.parametrize(
    "source",
    [
        "Sensitivity was 90.0% (90/100) and specificity 90.2% (415/460).",
        "Sensitivity and specificity were 90.0% and 90.2% (90/100 and 415/460).",
        "Sensitivity was 90/100 (90.0%), specificity 415/460 (90.2%).",
    ],
)
@pytest.mark.parametrize("name", list(CLOSE))
def test_counts_belong_to_one_metric(source, name):
    value, (successes, total) = CLOSE[name]
    metric, rejected = check_named(
        name, source, value, successes=successes, total=total
    )
    assert (metric.successes, metric.total, rejected) == (successes, total, [])

    successes, total = CLOSE[OTHER[name]][1]
    metric, rejected = check_named(
        name, source, value, successes=successes, total=total
    )
    assert (metric.value, metric.successes, metric.total) == (value, None, None)
    assert rejected == [f"{name}.successes", f"{name}.total"]


def test_counts_of_unclear_ownership_are_dropped():
    source = "Sensitivity and specificity were 90.0% and 90.2% (415/460)."
    metric, rejected = check_named(
        "specificity", source, 0.902, successes=415, total=460
    )
    assert (metric.successes, metric.total) == (None, None)
    assert rejected == ["specificity.successes", "specificity.total"]


@pytest.mark.parametrize(
    ("name", "value", "source"),
    [
        ("sensitivity", 0.87, "The AUC was 0.87 (95% CI 0.82-0.91)."),
        ("specificity", 0.87, "The kappa was 0.87."),
        ("specificity", 0.87, "Sensitivity was 87%."),
        ("sensitivity", 0.87, "The proportion of gradable images was 87%."),
        ("sensitivity", 0.87, "Sensitivity was high and the AUC was 0.87."),
        ("sensitivity", 0.87, "Sensitivity was high, and gradable images were 87%."),
        ("sensitivity", 0.87, "Sensitivity was high. Uptake was 87%."),
        ("sensitivity", 0.87, "In a sensitivity analysis, uptake was 87%."),
        ("sensitivity", 0.907, "Sensitivity was 87.2% and specificity 90.7%."),
        ("specificity", 0.872, "Sensitivity was 87.2% and specificity 90.7%."),
        ("sensitivity", 0.907, "Sensitivity and specificity were 87.2% and 90.7%."),
        ("specificity", 0.872, "Sensitivity and specificity were 87.2% and 90.7%."),
        ("sensitivity", 0.907, "We saw 87.2% sensitivity and 90.7% specificity."),
        ("specificity", 0.872, "We saw 87.2% sensitivity and 90.7% specificity."),
        ("specificity", 0.9, "Sensitivity and specificity were both 90%."),
    ],
)
def test_a_number_of_another_metric_does_not_verify(name, value, source):
    assert check_named(name, source, value) == (None, [name])


@pytest.mark.parametrize(
    ("name", "value", "source"),
    [
        ("sensitivity", 0.872, "Sensitivity and specificity were 87.2% and 90.7%."),
        ("specificity", 0.907, "Sensitivity and specificity were 87.2% and 90.7%."),
        ("specificity", 0.907, "Specificity and sensitivity were 90.7% and 87.2%."),
        ("sensitivity", 0.872, "We saw 87.2% sensitivity and 90.7% specificity."),
        ("specificity", 0.907, "We saw 87.2% sensitivity and 90.7% specificity."),
        ("sensitivity", 0.872, "At 90% specificity, sensitivity was 87.2%."),
        ("sensitivity", 0.872, "Sensitivity at 90% specificity was 87.2%."),
        ("specificity", 0.907, "The true negative rate was 90.7%."),
        ("sensitivity", 0.872, "Sensitivities of 87.2% were seen."),
    ],
)
def test_a_number_of_the_named_metric_verifies(name, value, source):
    metric, rejected = check_named(name, source, value)
    assert (metric.value, rejected) == (value, [])


@pytest.mark.parametrize(
    ("name", "value", "source", "quote"),
    [
        ("sensitivity", 0.87, "Sensitivity was 87%.", "was 87%"),
        (
            "specificity",
            0.872,
            "Sensitivity and specificity were 87.2% and 90.7%.",
            "specificity were 87.2%",
        ),
    ],
)
def test_a_quote_must_name_the_metric_and_cannot_trim_a_list(
    name, value, source, quote
):
    assert check_named(name, source, value, quote) == (None, [name])


# --- a competing threshold ---


@pytest.mark.parametrize(
    "source",
    [
        "Sensitivity rose from 80% at the manufacturer threshold to 95% at a "
        "threshold of 0.3.",
        "Compared with the manufacturer threshold, a lower threshold of 0.3 "
        "increased sensitivity to 95%.",
        "Unlike earlier studies that used the manufacturer threshold, we set a "
        "threshold of 0.3.",
        "We used the manufacturer threshold and also a higher cut-off.",
        "Results at the manufacturer threshold versus the study threshold are shown.",
        "We used the manufacturer threshold and a 0.3 threshold.",
    ],
)
def test_manufacturer_default_with_a_competing_threshold(source):
    assert check_category("threshold", "manufacturer_default", source) == (
        "not_stated",
        ["threshold"],
    )


# --- doubt words that do not govern the claim ---


@pytest.mark.parametrize(
    ("field", "claimed", "source"),
    [
        (
            "threshold",
            "manufacturer_default",
            "At the manufacturer's default threshold, sensitivity was 87.2% in "
            "adults without known retinopathy.",
        ),
        (
            "unit",
            "patient",
            "Per-patient sensitivity was 87.2% in participants with no history of "
            "laser treatment.",
        ),
        ("unit", "patient", "Per-patient sensitivity was 87% in May 2019."),
        (
            "unit",
            "eye",
            "In the eye-level analysis, sensitivity in older adults may be lower.",
        ),
        ("unit", "patient", "In May 2019 we did a per-patient analysis."),
    ],
)
def test_doubt_elsewhere_in_the_sentence_does_not_reject(field, claimed, source):
    assert check_category(field, claimed, source) == (claimed, [])


@pytest.mark.parametrize(
    ("field", "claimed", "source"),
    [
        ("unit", "patient", "Per-patient analysis, however, was not performed."),
        ("unit", "patient", "Per-patient analysis, which was planned, was dropped."),
        ("unit", "patient", "A per-patient analysis cannot be reported."),
        ("unit", "patient", "We report image results instead of per-patient results."),
        (
            "threshold",
            "manufacturer_default",
            "We did not, however, use the manufacturer threshold.",
        ),
        (
            "threshold",
            "manufacturer_default",
            "The manufacturer threshold was used by neither site, never by design.",
        ),
    ],
)
def test_doubt_that_governs_the_claim_still_rejects(field, claimed, source):
    assert check_category(field, claimed, source)[0] == "not_stated"


def test_a_number_two_names_could_claim_verifies_neither():
    source = "Sensitivity of 87% specificity reached 90%."
    assert check_named("specificity", source, 0.87) == (None, ["specificity"])
    assert check_named("specificity", source, 0.9)[1] == []


@pytest.mark.parametrize(
    ("source", "value"),
    [
        ("Sensitivity and specificity: 90/100 and 415/460 (90.0% and 90.2%).", 0.9),
        ("Sensitivity improved on 90/100 and 415/460 (90.2%).", 0.902),
    ],
)
def test_a_list_of_counts_ahead_of_values_is_unclear(source, value):
    metric, rejected = check_named(
        "sensitivity", source, value, successes=415, total=460
    )
    assert (metric.successes, metric.total) == (None, None)
    assert rejected == ["sensitivity.successes", "sensitivity.total"]


# --- review round 2 ---


@pytest.mark.parametrize(
    ("name", "value", "source"),
    [
        ("sensitivity", 0.91, "Sensitivity was 87%, and 91% of images were gradable."),
        (
            "sensitivity",
            0.091,
            "Sensitivity was 87.2%, and 9.1% of images were ungradable.",
        ),
        ("sensitivity", 0.23, "Sensitivity was 87.2%, and the referral rate was 23%."),
        (
            "sensitivity",
            0.23,
            "Sensitivity was 87.2%, and 23% of patients were referred.",
        ),
        (
            "sensitivity",
            0.41,
            "Sensitivity was 87.2% among the 41% of patients with mild DR.",
        ),
        (
            "sensitivity",
            0.95,
            "Sensitivity was 87.2% in the 1,234 participants (95% of those enrolled).",
        ),
        (
            "specificity",
            0.045,
            "Specificity was 90.7%, and 4.5% of patients were falsely referred.",
        ),
        (
            "sensitivity",
            0.801,
            "Sensitivity was 87.2%, compared with 80.1% for retinal specialists.",
        ),
        ("sensitivity", 0.91, "Sensitivity was high, and 91% of images were usable."),
        ("sensitivity", 0.41, "Sensitivity was assessed in 41% of patients."),
        ("sensitivity", 0.23, "Sensitivity was high; referral reached 23%."),
    ],
)
def test_a_name_does_not_take_another_clauses_number(name, value, source):
    assert check_named(name, source, value) == (None, [name])


@pytest.mark.parametrize(
    "source",
    [
        "Sensitivity was 80% at the manufacturer threshold and 95% at an optimal "
        "cut-off derived by Youden index.",
        "At the manufacturer threshold sensitivity was 80%, and at the "
        "study-specific threshold it was 95%.",
        "We used the manufacturer threshold and a study-derived threshold.",
        "Results are reported at the manufacturer threshold and at a "
        "high-sensitivity threshold.",
        "Using the manufacturer threshold and a threshold chosen by ROC analysis, "
        "sensitivity was 80% and 95%.",
        "Sensitivity was 80% at the manufacturer threshold and 95% at 0.3.",
        "The manufacturer threshold was used; an exploratory analysis used 0.3.",
        "The manufacturer threshold was used; with a more sensitive setting it was "
        "95%.",
        "We used the manufacturer threshold and a high-sensitivity setting.",
    ],
)
def test_a_second_operating_point_rejects_the_default(source):
    assert check_category("threshold", "manufacturer_default", source) == (
        "not_stated",
        ["threshold"],
    )


@pytest.mark.parametrize(
    "source",
    [
        "We used the manufacturer threshold of 0.5.",
        "We used the manufacturer threshold (0.5).",
        "We used the manufacturer threshold set at 0.5.",
        "Using the manufacturer threshold, sensitivity was 87% at a specificity of "
        "90%.",
        "Using the manufacturer threshold, sensitivity was 87% at 90% specificity.",
        "We evaluated the system at the manufacturer threshold versus graders.",
        "We used the manufacturer threshold in a primary care setting.",
        "Previously untreated eyes were analysed at the manufacturer threshold.",
        "The manufacturer threshold was used for patients who could not be graded "
        "manually.",
        "At the manufacturer threshold, results did not differ from human graders.",
    ],
)
def test_true_default_wording_still_passes(source):
    assert check_category("threshold", "manufacturer_default", source) == (
        "manufacturer_default",
        [],
    )


@pytest.mark.parametrize(
    ("field", "claimed", "source"),
    [
        (
            "unit",
            "patient",
            "No study, to our knowledge, has reported per-patient sensitivity.",
        ),
        (
            "unit",
            "patient",
            "It was not possible, given missing data, to perform a per-patient "
            "analysis.",
        ),
        (
            "unit",
            "patient",
            "We were unable, because of missing data, to perform a per-patient "
            "analysis.",
        ),
        ("unit", "patient", "In previous studies, per-patient analysis was used."),
        (
            "unit",
            "patient",
            "In a previous validation, per-patient sensitivity was 87.2%.",
        ),
        (
            "threshold",
            "manufacturer_default",
            "In a previous study, the manufacturer threshold was used.",
        ),
        (
            "threshold",
            "manufacturer_default",
            "In previous studies, the manufacturer threshold was used; here we used "
            "0.3.",
        ),
        ("unit", "patient", "Per-patient analysis was used in a previous study."),
        (
            "unit",
            "patient",
            "In patients with diabetes we could not perform a per-patient analysis.",
        ),
        (
            "unit",
            "patient",
            "A per-patient analysis in patients with diabetes was not performed.",
        ),
        ("custom", "custom:0.3", "In earlier work, a threshold of 0.3 was used."),
    ],
)
def test_a_denial_anywhere_around_the_claim_rejects(field, claimed, source):
    field = "threshold" if field == "custom" else field
    assert check_category(field, claimed, source)[0] == "not_stated"


@pytest.mark.parametrize(
    "source",
    [
        "Per-patient sensitivity was 87.2% in patients who had never been screened.",
        "Per-patient sensitivity was 87.2% in patients unable to attend clinic.",
        "Per-patient sensitivity was 87.2% among patients who could not attend "
        "clinic.",
        "Per-patient sensitivity was 87.2% in patients with unknown diabetes "
        "duration.",
        "Per-patient sensitivity was 87.2% for referable DR, not including macular "
        "oedema.",
        "Per-patient sensitivity was 87.2% and was not inferior to graders.",
        "Per-patient sensitivity was 87.2%, which did not differ from human graders.",
    ],
)
def test_doubt_inside_a_population_or_comparison_does_not_reject(source):
    assert check_category("unit", "patient", source) == ("patient", [])


# --- review round 3: a denial must govern the claim ---

P = ("unit", "patient")
M = ("threshold", "manufacturer_default")


@pytest.mark.parametrize(
    ("category", "source"),
    [
        (
            P,
            "In the per-patient analysis, sensitivity was 87.2% and specificity "
            "90.1%, with no significant difference from graders.",
        ),
        (
            P,
            "Per-patient analysis showed no significant difference between the "
            "system and graders.",
        ),
        (
            M,
            "The manufacturer default threshold was used, and there was no "
            "significant difference between sites.",
        ),
        (P, "Per-patient sensitivity was 87.2%, and no adverse events occurred."),
        (
            P,
            "Per-patient sensitivity was 87.2% and missed no cases of "
            "proliferative DR.",
        ),
        (P, "Per-patient sensitivity was 87.2% with no ungradable images."),
        (
            M,
            "Using the manufacturer's default threshold, there were no false "
            "negatives.",
        ),
        (P, "Per-patient analysis was performed prior to adjudication."),
        (P, "Per-patient sensitivity was 87.2%, comparable with prior reports."),
        (
            P,
            "Per-patient sensitivity was 87.2%, consistent with that in previous "
            "studies.",
        ),
        (
            P,
            "Per-patient analysis was used; patients with no DR on grading served "
            "as controls.",
        ),
        (M, "We used the manufacturer's default threshold and did not adjust it."),
        (M, "The manufacturer threshold was used for patients not previously diagnosed."),
        (P, "Per-patient sensitivity was 87.2% in individuals not previously screened."),
        (
            P,
            "Per-patient analysis was performed on 412 patients who had not been "
            "screened.",
        ),
        (
            P,
            "Per-patient sensitivity was 87.2% in patients with diabetes who had no "
            "retinal examination in the previous year.",
        ),
        (
            P,
            "In this prospective study of patients never previously screened, "
            "per-patient sensitivity was 87.2%.",
        ),
        (M, "The system ran in default mode at the manufacturer threshold."),
    ],
)
def test_a_denial_of_something_else_does_not_reject(category, source):
    field, claimed = category
    assert check_category(field, claimed, source) == (claimed, [])


@pytest.mark.parametrize(
    ("category", "source"),
    [
        (P, "Few studies have reported per-patient sensitivity."),
        (P, "Studies to date rarely report per-patient sensitivity."),
        (P, "Per-patient analysis has rarely been reported."),
        (M, "Other studies have used the manufacturer's default threshold."),
        (M, "Few studies have used the manufacturer default threshold."),
        (P, "Existing studies have used per-patient analysis."),
        (P, "Little is known about per-patient sensitivity."),
        (P, "Per-patient analysis was omitted."),
        (P, "Per-patient analysis remains to be done."),
        (P, "Per-patient analysis was absent in most included studies."),
        (P, "Per-patient sensitivity was not inferior to graders in previous studies."),
        (
            P,
            "Per-patient sensitivity was 87.2% in patients who had never been "
            "screened in previous studies.",
        ),
        (P, "No per-patient analysis was done."),
        (P, "Per-patient analysis was reported in no study."),
        (M, "At the manufacturer threshold, a high-sensitivity mode gave 95%."),
        (M, "We used the manufacturer threshold and a screening mode."),
    ],
)
def test_a_denial_that_governs_the_claim_rejects(category, source):
    field, claimed = category
    assert check_category(field, claimed, source) == ("not_stated", [field])


# --- review round 4: asides, background wording, comparisons ---


@pytest.mark.parametrize(
    "source",
    [
        "Results are preliminary, though per-patient analysis was not performed, "
        "and should be confirmed.",
        "Estimates may be biased, because per-patient analysis was not performed, "
        "in this cohort.",
        "Follow-up was short, however per-patient analysis was not performed, which "
        "limits inference.",
        "Results, for per-patient analysis, were not available.",
    ],
)
def test_an_aside_holding_the_claim_is_still_checked(source):
    assert check_category("unit", "patient", source) == ("not_stated", ["unit"])


@pytest.mark.parametrize(
    ("category", "source"),
    [
        (P, "Data on per-patient sensitivity are limited."),
        (P, "There are limited data on per-patient sensitivity."),
        (P, "There is limited evidence on per-patient sensitivity."),
        (P, "There is a paucity of data on per-patient sensitivity."),
        (M, "Data on performance at the manufacturer's default threshold are limited."),
        (P, "Further studies are needed to determine per-patient sensitivity."),
        (M, "Further studies are needed using the manufacturer's default threshold."),
        (P, "Many studies have reported per-patient sensitivity."),
        (P, "Most studies report per-patient sensitivity."),
        (M, "Most studies used the manufacturer's default threshold."),
        (M, "Several studies have used the manufacturer's default threshold."),
        (P, "Per-patient analysis was excluded."),
        (P, "We excluded the per-patient analysis."),
        (P, "Per-patient analysis was beyond the scope of this study."),
    ],
)
def test_background_wording_is_not_a_finding(category, source):
    field, claimed = category
    assert check_category(field, claimed, source) == ("not_stated", [field])


@pytest.mark.parametrize(
    ("category", "source"),
    [
        (P, "Per-patient sensitivity was 87.2%, higher than in previous studies."),
        (P, "As in previous studies, per-patient sensitivity was 87.2%."),
        (
            M,
            "At the manufacturer's default threshold, sensitivity was 87.2%, higher "
            "than in previous studies.",
        ),
        (M, "As in previous studies, the manufacturer's default threshold was used."),
    ],
)
def test_a_comparison_with_previous_studies_is_a_finding(category, source):
    field, claimed = category
    assert check_category(field, claimed, source) == (claimed, [])
