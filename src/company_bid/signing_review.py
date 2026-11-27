"""Keep explicit signing exemptions with their original conditions."""

import re


_SIGNING_EXEMPTION = re.compile(
    r"(?:不要求|无需|无须|不必|不需(?:要)?|免于|免予)(?:再|另行|另外|纸质|手写|电子|人工|本人|亲自)*"
    r"(?:签字|签署|签名|签章|盖章|加盖(?:单位)?(?:公章|印章))"
)


def signing_exemption_clauses(text: str) -> list[str]:
    """Keep the full source clause so a conditional exception stays conditional."""
    return [clause for part in re.split(r"[。；;！？!?]", text)
            if (clause := part.strip()) and _SIGNING_EXEMPTION.search(re.sub(r"\s+", "", clause))]
