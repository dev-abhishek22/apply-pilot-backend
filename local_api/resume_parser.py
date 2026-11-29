from __future__ import annotations

import re
from datetime import date
from typing import Any


_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_URL_RE = re.compile(
    r"(?:(?:https?://|www\.)[^\s<>]+|(?:linkedin\.com/in|github\.com|gitlab\.com)/[^\s<>]+)",
    re.I,
)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s().-]{8,}\d)(?!\d)")
_ROLE_RE = re.compile(
    r"\b(?:software|backend|frontend|full[ -]?stack|web|mobile|data|cloud|platform|"
    r"devops|machine learning|ml|ai|qa|test|security|site reliability|sre)\b.*"
    r"\b(?:engineer|developer|architect|analyst|specialist|consultant|intern)\b|"
    r"\b(?:engineer|developer|architect|analyst|specialist|consultant|intern)\b",
    re.I,
)
_DEGREE_RE = re.compile(
    r"\b(?:b\.?\s?tech|m\.?\s?tech|b\.?\s?e\.?|m\.?\s?e\.?|bachelor(?:'s)?|"
    r"master(?:'s)?|bca|mca|mba|bsc|msc|ph\.?d|diploma|secondary|high school)\b",
    re.I,
)
_INSTITUTION_RE = re.compile(
    r"\b(?:university|college|institute|school|academy|polytechnic)\b", re.I
)
_DATE_TOKEN = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?)\.?\s+\d{4}|(?:19|20)\d{2}"
)
_DATE_RANGE_RE = re.compile(
    rf"(?P<start>{_DATE_TOKEN})\s*(?:-|–|—|to)\s*"
    rf"(?P<end>present|current|now|{_DATE_TOKEN})",
    re.I,
)
_YEAR_RANGE_RE = re.compile(
    r"\b(?P<start>(?:19|20)\d{2})\s*(?:-|–|—|to)\s*"
    r"(?P<end>(?:19|20)\d{2}|present|current)\b",
    re.I,
)
_BULLET_RE = re.compile(r"^[\s\u2022\u25cf\u25aa\u25e6▪●◦*-]+")

_SECTION_ALIASES: dict[str, set[str]] = {
    "summary": {
        "summary", "professional summary", "profile", "professional profile",
        "career summary", "objective", "career objective", "about me",
    },
    "skills": {
        "skills", "technical skills", "core skills", "key skills", "technologies",
        "technology", "tech stack", "tools & technologies", "tools and technologies",
        "expertise", "competencies",
    },
    "experience": {
        "experience", "work experience", "professional experience", "employment",
        "employment history", "work history", "career history",
    },
    "education": {
        "education", "academic background", "academic qualifications", "academics",
        "qualification", "qualifications",
    },
    "certifications": {
        "certifications", "certification", "licenses & certifications",
        "licenses and certifications", "courses & certifications",
        "courses and certifications",
    },
    "projects": {"projects", "personal projects", "key projects", "project experience"},
    "awards": {"awards", "achievements", "honors", "honours"},
    "languages": {"languages", "language proficiency"},
}
_ALL_HEADINGS = {item for aliases in _SECTION_ALIASES.values() for item in aliases}

_SKILL_ALIASES: dict[str, tuple[str, ...]] = {
    "JavaScript": ("javascript", "ecmascript"),
    "TypeScript": ("typescript",),
    "Node.js": ("node.js", "nodejs", "node js"),
    "NestJS": ("nestjs", "nest.js", "nest js"),
    "Express.js": ("express.js", "expressjs", "express js"),
    "React": ("react.js", "reactjs", "react"),
    "Next.js": ("next.js", "nextjs", "next js"),
    "Angular": ("angular",),
    "Vue.js": ("vue.js", "vuejs", "vue"),
    "HTML": ("html5", "html"),
    "CSS": ("css3", "css"),
    "Python": ("python",),
    "Django": ("django",),
    "FastAPI": ("fastapi",),
    "Flask": ("flask",),
    "Java": ("java",),
    "Spring Boot": ("spring boot", "springboot"),
    "C++": ("c++",),
    "C#": ("c#", "c sharp"),
    "Go": ("golang", "go language"),
    "Ruby": ("ruby",),
    "PHP": ("php",),
    "SQL": ("sql",),
    "MySQL": ("mysql",),
    "PostgreSQL": ("postgresql", "postgres"),
    "MongoDB": ("mongodb", "mongo db"),
    "Redis": ("redis",),
    "Elasticsearch": ("elasticsearch", "elastic search"),
    "DynamoDB": ("dynamodb", "dynamo db"),
    "AWS": ("amazon web services", "aws"),
    "Azure": ("microsoft azure", "azure"),
    "Google Cloud": ("google cloud platform", "google cloud", "gcp"),
    "Docker": ("docker",),
    "Kubernetes": ("kubernetes", "k8s"),
    "Terraform": ("terraform",),
    "Jenkins": ("jenkins",),
    "Git": ("git",),
    "Linux": ("linux",),
    "REST APIs": ("restful api", "rest api", "rest apis"),
    "GraphQL": ("graphql",),
    "Microservices": ("microservices", "micro services"),
    "System Design": ("system design",),
    "Kafka": ("apache kafka", "kafka"),
    "RabbitMQ": ("rabbitmq", "rabbit mq"),
    "RAG": ("retrieval augmented generation", "rag"),
    "Vector Search": ("vector search", "vector database", "vector db"),
    "Machine Learning": ("machine learning",),
    "TensorFlow": ("tensorflow",),
    "PyTorch": ("pytorch",),
}

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7,
    "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def _clean_lines(text: str) -> list[str]:
    return [
        re.sub(r"\s+", " ", line.replace("\xa0", " ")).strip()
        for line in text.replace("\r", "\n").split("\n")
        if re.sub(r"\s+", " ", line.replace("\xa0", " ")).strip()
    ]


def _plain(line: str) -> str:
    return _BULLET_RE.sub("", line).strip(" |:;-–—\t")


def _heading(line: str) -> str:
    return re.sub(r"[^a-z0-9&+ ]", "", _plain(line).casefold()).strip()


def _section(lines: list[str], name: str) -> list[str]:
    aliases = _SECTION_ALIASES[name]
    start: int | None = None
    for index, line in enumerate(lines):
        heading = _heading(line)
        if start is None:
            if heading in aliases:
                start = index + 1
            continue
        if heading in _ALL_HEADINGS:
            return lines[start:index]
    return lines[start:] if start is not None else []


def _alias_pattern(alias: str) -> str:
    escaped = re.escape(alias.casefold())
    escaped = escaped.replace(r"\ ", r"[\s._-]*")
    return rf"(?<![a-z0-9]){escaped}(?![a-z0-9])"


def _parse_date_token(value: str, *, is_end: bool = False) -> date | None:
    value = value.strip().rstrip(".").casefold()
    if value in {"present", "current", "now"}:
        return None
    year_match = re.search(r"(?:19|20)\d{2}", value)
    if not year_match:
        return None
    year = int(year_match.group())
    month = 12 if is_end else 1
    for token, candidate in _MONTHS.items():
        if re.search(rf"\b{re.escape(token)}\b", value):
            month = candidate
            break
    return date(year, month, 1)


def _date_range(match: re.Match[str]) -> tuple[date, date | None, bool] | None:
    start = _parse_date_token(match.group("start"))
    end_token = match.group("end")
    current = end_token.casefold() in {"present", "current", "now"}
    end = _parse_date_token(end_token, is_end=True)
    if not start:
        return None
    return start, end, current


def _looks_location(value: str) -> bool:
    lowered = value.casefold()
    return bool(
        re.search(
            r"\b(?:remote|hybrid|india|gurugram|gurgaon|noida|delhi|bengaluru|bangalore|"
            r"pune|mumbai|hyderabad|chennai|kolkata|lucknow|new york|london|singapore)\b",
            lowered,
        )
        or re.search(r"\b[A-Z][a-z]+,\s*[A-Z][a-z]+\b", value)
    )


def _contact(lines: list[str]) -> dict[str, Any]:
    header = "\n".join(lines[:18])
    email_match = _EMAIL_RE.search(header)
    links: list[str] = []
    for match in _URL_RE.findall(header):
        link = match.rstrip(".,;)")
        if link.casefold() not in {item.casefold() for item in links}:
            links.append(link)
    phone: str | None = None
    for match in _PHONE_RE.finditer(header):
        candidate = match.group().strip()
        digits = re.sub(r"\D", "", candidate)
        if 10 <= len(digits) <= 15 and not re.fullmatch(r"(?:19|20)\d{2}(?:19|20)\d{2}", digits):
            phone = candidate
            break
    name: str | None = None
    for line in lines[:8]:
        candidate = _plain(line)
        if not candidate or _EMAIL_RE.search(candidate) or _URL_RE.search(candidate):
            continue
        if _PHONE_RE.search(candidate) or _ROLE_RE.search(candidate):
            continue
        words = re.findall(r"[A-Za-z][A-Za-z'.-]*", candidate)
        if 2 <= len(words) <= 5 and len(" ".join(words)) <= 80:
            name = " ".join(words)
            break
    return {
        "name": name,
        "email": email_match.group() if email_match else None,
        "phone": phone,
        "links": links,
    }


def _headline(lines: list[str], name: str | None) -> str | None:
    for line in lines[:16]:
        candidate = _plain(line)
        if not candidate or candidate == name:
            continue
        if _ROLE_RE.search(candidate) and len(candidate) <= 180:
            return candidate
    return None


def _location(lines: list[str]) -> tuple[str | None, str | None]:
    first_section = next(
        (index for index, line in enumerate(lines) if _heading(line) in _ALL_HEADINGS),
        min(len(lines), 12),
    )
    header_lines = lines[: min(first_section, 18)]
    for line in header_lines:
        candidate = _plain(line)
        explicit = re.search(r"(?:location|based in)\s*[:|-]\s*(.+)$", candidate, re.I)
        if explicit:
            location = explicit.group(1).strip()
            return location, "India" if "india" in location.casefold() else None
    for line in header_lines:
        for part in re.split(r"\s*[|•]\s*", _plain(line)):
            candidate = part.strip()
            if (
                candidate
                and len(candidate) <= 80
                and _looks_location(candidate)
                and not _INSTITUTION_RE.search(candidate)
                and not _DATE_RANGE_RE.search(candidate)
                and not _EMAIL_RE.search(candidate)
                and not _URL_RE.search(candidate)
                and not _PHONE_RE.search(candidate)
            ):
                return candidate, "India" if "india" in candidate.casefold() else None
    for line in header_lines:
        candidate = _plain(line)
        if len(candidate) <= 80 and _looks_location(candidate):
            if not (
                _INSTITUTION_RE.search(candidate)
                or _DATE_RANGE_RE.search(candidate)
                or _EMAIL_RE.search(candidate)
                or _URL_RE.search(candidate)
                or _PHONE_RE.search(candidate)
            ):
                return candidate, "India" if "india" in candidate.casefold() else None
    return None, None


def _summary(lines: list[str]) -> str | None:
    values = [_plain(line) for line in _section(lines, "summary")]
    values = [item for item in values if item]
    if not values:
        return None
    return " ".join(values)[:4_000]


def _role_candidates(lines: list[str], index: int, match: re.Match[str], previous_date_index: int) -> list[str]:
    current = lines[index]
    inline = (current[: match.start()] + " | " + current[match.end() :]).strip(" |:;-–—")
    candidates: list[str] = []
    if inline:
        candidates.extend(item.strip() for item in re.split(r"\s*[|•]\s*|\s+@\s+", inline) if item.strip())
    lower = max(previous_date_index + 1, index - 3, 0)
    for value in lines[lower:index]:
        if _BULLET_RE.match(value):
            continue
        plain = _plain(value)
        if plain and not _DATE_RANGE_RE.search(plain):
            candidates.append(plain)
    unique: list[str] = []
    for item in candidates:
        item = item[:255].strip()
        if item and item.casefold() not in {value.casefold() for value in unique}:
            unique.append(item)
    return unique


def _work_experiences(lines: list[str]) -> list[dict[str, Any]]:
    section = _section(lines, "experience")
    if not section:
        return []
    matches = [(index, _DATE_RANGE_RE.search(line)) for index, line in enumerate(section)]
    matches = [(index, match) for index, match in matches if match]
    rows: list[dict[str, Any]] = []
    previous_date_index = -1
    for position, (index, match) in enumerate(matches):
        parsed = _date_range(match)
        if not parsed:
            continue
        start, end, current = parsed
        candidates = _role_candidates(section, index, match, previous_date_index)
        previous_date_index = index
        title = next((item for item in candidates if _ROLE_RE.search(item)), None)
        company = next(
            (
                item for item in candidates
                if item != title
                and not _looks_location(item)
                and not _EMAIL_RE.search(item)
                and not _URL_RE.search(item)
                and len(item) <= 255
            ),
            None,
        )
        # Keep dated incomplete rows in the preview. The UI can ask the user to
        # supply the missing title/company; the apply endpoint refuses to save
        # an incomplete row.
        if not title and not company:
            continue
        suffix = section[index][match.end() :].strip(" |:;-–—")
        location = suffix[:255] if suffix and _looks_location(suffix) else None
        next_index = matches[position + 1][0] if position + 1 < len(matches) else len(section)
        description_lines = [
            _plain(value) for value in section[index + 1 : next_index]
            if _BULLET_RE.match(value) and _plain(value)
        ]
        internship = bool(re.search(r"\bintern(?:ship)?\b", f"{title or ''} {company or ''}", re.I))
        rows.append(
            {
                "company": company or "",
                "title": title or "",
                "employment_type": (
                    "internship" if internship else "full_time" if title and company else None
                ),
                "location": location,
                "start_date": start,
                "end_date": end,
                "is_current": current,
                "description": "\n".join(description_lines)[:20_000] or None,
            }
        )
    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, date]] = set()
    for row in rows:
        key = (row["company"].casefold(), row["title"].casefold(), row["start_date"])
        if key not in seen:
            unique.append(row)
            seen.add(key)
    return unique


def _explicit_experience_months(text: str) -> int:
    duration = (
        r"(\d{1,2}(?:\.\d+)?)\+?\s*(?:years?|yrs?)\b"
        r"(?:\s*(?:and|,)?\s*(\d{1,2})\s*(?:months?|mos?))?"
    )
    combined = re.search(
        rf"\b{duration}\s+(?:of\s+)?(?:total\s+|overall\s+|professional\s+|"
        rf"work\s+|industry\s+)?experience\b",
        text,
        re.I,
    )
    if not combined:
        combined = re.search(
            rf"\b(?:total|overall|professional|work|industry)\s+(?:\w+\s+){{0,2}}"
            rf"experience\b[^\n,;.]*?{duration}",
            text,
            re.I,
        )
    if not combined:
        combined = re.search(
            rf"(?:^|\n)\s*experience\s*[:|-]\s*{duration}",
            text,
            re.I,
        )
    if combined:
        result = round(float(combined.group(1)) * 12)
        if combined.group(2):
            result += int(combined.group(2))
        return min(result, 720)
    standalone_months = re.search(
        r"\b(\d{1,2})\s*(?:months?|mos?)\s+(?:of\s+)?(?:total\s+|overall\s+|"
        r"professional\s+|work\s+|industry\s+)?experience\b",
        text,
        re.I,
    )
    return min(int(standalone_months.group(1)), 720) if standalone_months else 0


def _work_experience_months(rows: list[dict[str, Any]]) -> int:
    months: set[int] = set()
    today = date.today()
    for row in rows:
        if (
            not row.get("company")
            or not row.get("title")
            or row.get("employment_type") == "internship"
        ):
            continue
        start: date = row["start_date"]
        end: date = row.get("end_date") or today
        start_index = start.year * 12 + start.month - 1
        end_index = end.year * 12 + end.month - 1
        if end_index >= start_index:
            months.update(range(start_index, end_index + 1))
    return min(len(months), 720)


def _skill_experience_months(text: str, aliases: tuple[str, ...]) -> int:
    for alias in aliases:
        pattern = _alias_pattern(alias)
        after = re.search(
            rf"{pattern}(?:\s*[:|,()/-]\s*|.{{0,30}}?\bfor\s+)"
            rf"(\d{{1,2}}(?:\.\d+)?)\s*(years?|yrs?|months?|mos?)\b",
            text,
            re.I,
        )
        before = re.search(
            rf"\b(\d{{1,2}}(?:\.\d+)?)\s*(years?|yrs?|months?|mos?)\s+"
            rf"(?:(?:of|with|using|in)\s+)?{pattern}(?:\s+experience)?\b|"
            rf"\b(\d{{1,2}}(?:\.\d+)?)\s*(years?|yrs?|months?|mos?)\s+"
            rf"(?:of\s+)?experience\s+(?:in|with|using)\s+{pattern}",
            text,
            re.I,
        )
        found = after or before
        if found:
            groups = found.groups()
            number_index = 0 if groups[0] is not None else 2
            number = float(groups[number_index])
            unit = groups[number_index + 1].casefold()
            return min(round(number * 12) if unit.startswith(("year", "yr")) else round(number), 720)
    return 0


def _has_positive_skill_mention(text: str, aliases: tuple[str, ...]) -> bool:
    for alias in aliases:
        for match in re.finditer(_alias_pattern(alias), text, re.I):
            prefix = text[max(0, match.start() - 48) : match.start()].casefold()
            context = text[max(0, match.start() - 24) : min(len(text), match.end() + 32)].casefold()
            if re.search(
                r"\b(?:no|not|without|never(?:\s+have)?(?:\s+used)?|lack(?:ing|s)?)"
                r"(?:\s+[a-z0-9+#.-]+){0,4}\s*$",
                prefix,
            ):
                continue
            if re.search(
                rf"\b(?:no|not|without)\s+{_alias_pattern(alias)}\s+"
                r"(?:experience|knowledge|skill|skills|exposure)\b",
                context,
                re.I,
            ):
                continue
            return True
    return False


def _skills(lines: list[str], text: str) -> list[dict[str, Any]]:
    skills_text = "\n".join(_section(lines, "skills"))
    # A dedicated Skills section is the candidate's authoritative positive
    # declaration. Elsewhere, technologies often occur in negative statements
    # ("no Java experience") or only as project context.
    searchable = skills_text or text
    rows: list[dict[str, Any]] = []
    for canonical, aliases in _SKILL_ALIASES.items():
        if not _has_positive_skill_mention(searchable, aliases):
            continue
        months = _skill_experience_months(text, aliases)
        proficiency = "intermediate"
        if months and months < 12:
            proficiency = "beginner"
        elif months >= 48:
            proficiency = "advanced"
        rows.append(
            {
                "name": canonical,
                "experience_months": months,
                "proficiency": proficiency,
                "last_used_year": None,
                "is_primary": False,
            }
        )
    return rows


def _educations(lines: list[str]) -> list[dict[str, Any]]:
    section = _section(lines, "education")
    if not section:
        return []
    rows: list[dict[str, Any]] = []
    for index, line in enumerate(section):
        plain = _plain(line)
        degree_match = _DEGREE_RE.search(plain)
        if not degree_match:
            continue
        nearby = section[max(0, index - 2) : min(len(section), index + 3)]
        parts = [item.strip() for item in re.split(r"\s*[|•]\s*", plain) if item.strip()]
        degree = next((item for item in parts if _DEGREE_RE.search(item)), plain)
        institution = next(
            (item for item in parts if item != degree and _INSTITUTION_RE.search(item)),
            None,
        )
        if not institution:
            institution = next(
                (
                    _plain(item) for item in nearby
                    if _plain(item) != plain and _INSTITUTION_RE.search(_plain(item))
                ),
                None,
            )
        if not institution:
            continue
        context = " | ".join(_plain(item) for item in nearby)
        years = _YEAR_RANGE_RE.search(context)
        start_year = int(years.group("start")) if years else None
        end_value = years.group("end") if years else None
        end_year = int(end_value) if end_value and end_value.isdigit() else None
        grade_match = re.search(
            r"\b(?:cgpa|gpa|grade|percentage)\s*[:|-]?\s*([0-9.]+\s*%?|[A-F][+-]?)",
            context,
            re.I,
        )
        field_match = re.search(r"\b(?:in|of)\s+([^|,;]+)", degree, re.I)
        rows.append(
            {
                "institution": institution[:255],
                "degree": degree[:255],
                "field_of_study": field_match.group(1).strip()[:255] if field_match else None,
                "start_year": start_year,
                "end_year": end_year,
                "grade": grade_match.group(1).strip()[:64] if grade_match else None,
                "description": None,
            }
        )
    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (row["institution"].casefold(), row["degree"].casefold())
        if key not in seen:
            unique.append(row)
            seen.add(key)
    return unique


def _certifications(lines: list[str]) -> list[dict[str, Any]]:
    section = _section(lines, "certifications")
    rows: list[dict[str, Any]] = []
    for line in section:
        plain = _plain(line)
        if not plain or _URL_RE.fullmatch(plain) or _YEAR_RANGE_RE.fullmatch(plain):
            continue
        if len(plain) > 255 or len(plain) < 3:
            continue
        parts = [item.strip() for item in re.split(r"\s*[|•]\s*", plain) if item.strip()]
        name = parts[0]
        if re.match(r"^(?:issued|credential|expires?)\b", name, re.I):
            continue
        rows.append(
            {
                "name": name[:255],
                "issuer": parts[1][:255] if len(parts) > 1 else None,
                "issued_date": None,
                "expiry_date": None,
                "credential_url": next(iter(_URL_RE.findall(plain)), None),
            }
        )
    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (row["name"].casefold(), (row.get("issuer") or "").casefold())
        if key not in seen:
            unique.append(row)
            seen.add(key)
    return unique


def parse_resume_text(text: str) -> dict[str, Any]:
    """Extract a conservative, reviewable profile draft from PDF text.

    This parser deliberately avoids guessing values that are not present in the
    resume. The preview is not persisted until the user explicitly selects
    fields/items in the import endpoint.
    """

    text = str(text or "").strip()
    if not text:
        raise ValueError("Resume has no extractable text")
    lines = _clean_lines(text)
    contact = _contact(lines)
    location, country = _location(lines)
    work = _work_experiences(lines)
    summary = _summary(lines)
    explicit_months = _explicit_experience_months("\n".join(lines[:30]) + "\n" + (summary or ""))
    calculated_months = _work_experience_months(work)
    # Prefer an explicit "2.5+ years" statement when present. A date range
    # ending in "Present" grows with the calendar and can overstate the value
    # the candidate intentionally published on the resume.
    total_months = explicit_months or calculated_months
    basics = {
        "phone": contact.get("phone"),
        "headline": _headline(lines, contact.get("name")),
        "summary": summary,
        "location": location,
        "country": country,
        "total_experience_months": total_months or None,
    }
    skills = _skills(lines, text)
    education = _educations(lines)
    certifications = _certifications(lines)
    warnings: list[str] = []
    if not skills:
        warnings.append("No skills could be identified reliably; add them manually.")
    else:
        unknown_skill_months = [item["name"] for item in skills if not item["experience_months"]]
        if unknown_skill_months:
            warnings.append(
                "The resume did not state experience duration for "
                f"{len(unknown_skill_months)} detected skill(s). Zero months means unknown, "
                "and the default proficiency must be reviewed before importing."
            )
    incomplete_work = [item for item in work if not item.get("company") or not item.get("title")]
    if incomplete_work:
        warnings.append(
            f"{len(incomplete_work)} dated work experience entr"
            f"{'y is' if len(incomplete_work) == 1 else 'ies are'} incomplete. "
            "Add the missing company/title before selecting it for import."
        )
    elif not work:
        warnings.append("No dated work experience could be identified reliably.")
    if not education:
        warnings.append("No education entry could be identified reliably.")
    if not summary:
        warnings.append("No dedicated professional summary section was found.")
    warnings.append("Review every selected value before importing; resume layouts vary.")
    return {
        "contact": contact,
        "basics": basics,
        "skills": skills,
        "work_experiences": work,
        "educations": education,
        "certifications": certifications,
        "warnings": warnings,
    }
