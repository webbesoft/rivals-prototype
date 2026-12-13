from typing import TypedDict

from django import forms
from django.core import signing


class TransferPlayer(TypedDict):
    id: int
    name: str
    position: int
    club: str
    points: list[float]


class PlanningInputForm(forms.Form):
    free_transfers = forms.IntegerField(
        label="Available free transfers",
        required=False,
        min_value=0,
        max_value=5,
        widget=forms.NumberInput(
            attrs={"class": "border border-gray-300 p-2 w-20", "placeholder": "—"}
        ),
    )


class LineupInputForm(forms.Form):
    season = forms.CharField(widget=forms.HiddenInput)
    gameweek = forms.IntegerField(widget=forms.HiddenInput)
    mode = forms.ChoiceField(
        label="Compare transfers against",
        choices=[
            ("planned", "My planned XI and captain"),
            ("optimised", "Best projected XI and captain"),
        ],
    )

    def __init__(self, *args, engine, initial_lineup=None, plan_squad=None, **kwargs):
        from rivals.services.decision_engine import POSITIONS

        kwargs.setdefault("auto_id", "lineup_%s")
        super().__init__(*args, **kwargs)
        self.engine = engine
        data = engine.inputs()
        self.squad = data["ids"] if plan_squad is None else plan_squad
        choices = [
            (
                pid,
                f"{engine.name(pid)} · {POSITIONS[engine.players[pid]['element_type']]}",
            )
            for pid in self.squad
        ]
        lineup = data.get("lineup") or initial_lineup or {}
        if plan_squad is not None:
            lineup = initial_lineup or {}
            self.fields["mode"].choices = [("planned", "Saved plan XI")]
            self.fields["mode"].widget = forms.HiddenInput()
        self.fields["starters"] = forms.TypedMultipleChoiceField(
            label="Starting XI",
            choices=choices,
            coerce=int,
            required=False,
            widget=forms.CheckboxSelectMultiple,
        )
        for name, label in (("captain", "Captain"), ("vice", "Vice-captain")):
            self.fields[name] = forms.TypedChoiceField(
                label=label,
                choices=choices,
                coerce=int,
                required=False,
                empty_value=None,
            )
        self.initial.update(
            season=engine.context["season"],
            gameweek=engine.context["decision_gameweek"],
            mode=(
                "planned"
                if plan_squad is not None or data.get("lineup")
                else "optimised"
            ),
            starters=lineup.get("xi", []),
            captain=lineup.get("captain"),
            vice=lineup.get("vice"),
        )
        if self.is_bound and self.data.get(self.add_prefix("mode")) == "optimised":
            # Ignore stale player IDs before Django runs individual choice validators.
            self.data = self.data.copy()
            for name in ("starters", "captain", "vice"):
                self.data.pop(self.add_prefix(name), None)

    def clean(self):
        from rivals.services.planned_lineup import validate_lineup

        cleaned = super().clean()
        if (
            cleaned.get("season") != self.engine.context["season"]
            or cleaned.get("gameweek") != self.engine.context["decision_gameweek"]
        ):
            raise forms.ValidationError(
                "The deadline has changed. Reload before choosing your XI."
            )
        lineup = {}
        if cleaned.get("mode") == "planned":
            lineup = {
                "xi": cleaned.get("starters", []),
                "captain": cleaned.get("captain"),
                "vice": cleaned.get("vice"),
            }
            try:
                validate_lineup(lineup, self.squad, self.engine.players)
            except ValueError as error:
                raise forms.ValidationError(str(error))
        cleaned["lineup"] = lineup
        return cleaned


class FreeHitForm(forms.Form):
    starters = forms.TypedMultipleChoiceField(
        coerce=int, widget=forms.CheckboxSelectMultiple, required=False
    )
    captain = forms.TypedChoiceField(coerce=int, widget=forms.RadioSelect)

    def __init__(self, data, *, planner, state, row, clubs):
        from rivals.services.decision_engine import POSITIONS

        super().__init__(data)
        self.planner, self.state = planner, state
        players = planner.players
        week = planner.weeks.index(row["gameweek"])
        prices, budget = planner.free_hit_budget(
            state.squad, state.discounts, state.bank
        )
        self.budget = budget / 10
        self.prices = prices
        self.remaining = (budget - sum(prices[p] for p in row["ids"])) / 10
        self.slot_ids = sorted(
            row["ids"],
            key=lambda p: (
                players[p]["pos"],
                p not in row["xi"],
                players[p]["name"],
                p,
            ),
        )
        roles = [(p, players[p]["name"]) for p in self.slot_ids]
        self.fields["starters"].choices = self.fields["captain"].choices = roles
        self.initial.update(starters=row["xi"], captain=row["captain"])
        choices = {pos: [] for pos in POSITIONS}
        for pid, player in sorted(
            players.items(), key=lambda item: (item[1]["name"], item[0])
        ):
            if player["buy"] or pid in state.squad:
                label = f"{player['name']} · {clubs.get(player['club'], player['club'])} · £{prices[pid] / 10:.1f}m · {player['scores'][week]:.1f} pts"
                choices[player["pos"]].append((pid, label))
        for slot in self.slot_ids:
            pos = players[slot]["pos"]
            locked = slot in planner.unknown_sales
            self.fields[f"player_{slot}"] = forms.TypedChoiceField(
                label=f"{POSITIONS[pos]} · {players[slot]['name']}",
                choices=[
                    c
                    for c in choices[pos]
                    if c[0] == slot
                    or (not locked and c[0] not in planner.unknown_sales)
                ],
                initial=slot,
                coerce=int,
                disabled=locked,
            )

    def slots(self):
        return zip(
            (self[f"player_{p}"] for p in self.slot_ids),
            self["starters"].subwidgets,
            self["captain"].subwidgets,
            strict=True,
        )

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        picks = {p: cleaned[f"player_{p}"] for p in self.slot_ids}
        ids = list(picks.values())
        xi = [picks[p] for p in cleaned["starters"]]
        captain = picks[cleaned["captain"]]
        try:
            self.planner.validate_free_hit(self.state, ids, (xi, captain))
        except ValueError as error:
            raise forms.ValidationError(str(error)) from error
        self.remaining = self.budget - sum(self.prices[p] for p in ids) / 10
        cleaned["selection"] = {"ids": ids, "xi": xi, "captain": captain}
        return cleaned


class DecisionInputForm(PlanningInputForm):
    season = forms.CharField(widget=forms.HiddenInput)
    gameweek = forms.IntegerField(widget=forms.HiddenInput)
    bank = forms.DecimalField(
        label="Current bank (£m)",
        required=False,
        min_value=0,
        max_digits=5,
        decimal_places=1,
    )
    squad_confirmed = forms.BooleanField(required=False, widget=forms.HiddenInput)
    defaults_token = forms.CharField(required=False, widget=forms.HiddenInput)
    horizon = forms.TypedChoiceField(
        label="Plan ahead",
        choices=[(n, f"{n} gameweeks") for n in range(3, 7)],
        coerce=int,
        initial=5,
    )
    strategy = forms.ChoiceField(
        label="Approach",
        choices=[("protect", "Protect my lead"), ("chase", "Chase a gap")],
    )

    def __init__(self, *args, engine, edit_plan=None, **kwargs):
        from decimal import Decimal

        from rivals.models import MiniLeague, Team
        from rivals.services.active_player_forecast import build_player_forecast

        super().__init__(*args, **kwargs)
        self.engine = engine
        data = engine.inputs()
        if edit_plan:
            saved = edit_plan.snapshot.get("report", {}).get("inputs", {})
            data.update(
                {
                    k: saved[k]
                    for k in ("horizon", "strategy", "league_id", "rival_id")
                    if k in saved
                }
            )
            data["manual"] = [
                (m["out"], m["in"]) for m in edit_plan.snapshot["chosen"]["moves"]
            ]
        self.initial.update(
            {
                "season": engine.context["season"],
                "gameweek": engine.context["decision_gameweek"],
                "bank": (
                    Decimal(data["bank"]) / 10 if data["bank"] is not None else None
                ),
                "free_transfers": data["free_transfers"],
                "squad_confirmed": True,
                "defaults_token": signing.dumps(
                    {
                        "user": engine.user.pk,
                        "team": engine.team.pk,
                        "free_transfers": data["free_transfers"],
                        "bank": data["bank"],
                        "sales": data["confirmed_sales"],
                    },
                    salt="planning-defaults",
                ),
                "horizon": data["horizon"],
                "strategy": data["strategy"],
            }
        )
        leagues = MiniLeague.objects.filter(
            user_minileagues__user=engine.user,
            user_minileagues__active=True,
            active=True,
        ).distinct()
        self.fields["target_league"] = forms.ModelChoiceField(
            label="Target mini-league", queryset=leagues, required=False
        )
        chosen = self.data.get("target_league") if self.is_bound else data["league_id"]
        try:
            chosen_id = int(chosen) if chosen else None
        except (ValueError, TypeError):
            chosen_id = None
        rivals = (
            Team.objects.filter(
                mini_league_teams__mini_league_id=chosen_id,
                mini_league_teams__season=engine.context["season"],
            )
            .exclude(pk=engine.team.pk)
            .distinct()
            if leagues.filter(pk=chosen_id).exists()
            else Team.objects.none()
        )
        self.fields["target_league"].widget.attrs[
            "onchange"
        ] = "this.form.elements.target_rival.length = 1; this.form.elements.rival_search.value = '';"
        self.fields["target_rival"] = forms.ModelChoiceField(
            label="Key rival",
            queryset=rivals,
            required=False,
            empty_label="Auto: league leader",
        )
        from rivals.services.planner_rival_choices import rival_choices

        selected_rival = (
            self.data.get("target_rival") if self.is_bound else data["rival_id"]
        )
        widget = self.fields["target_rival"].widget
        assert isinstance(widget, forms.Select)
        widget.choices = rival_choices(rivals, selected=selected_rival)
        self.initial.update(target_league=chosen_id, target_rival=data["rival_id"])
        self.squad_rows = []
        # Slots retain their position when managers update post-deadline holdings.
        for index, pid in enumerate(data["ids"]):
            pos = engine.players[pid]["element_type"]
            choices = [
                (
                    player_id,
                    f"{engine.name(player_id)} · £{player.get('now_cost', 0) / 10:.1f}m",
                )
                for player_id, player in engine.players.items()
                if player["element_type"] == pos
            ]
            self.fields[f"owned_{index}"] = forms.TypedChoiceField(
                choices=sorted(choices, key=lambda item: item[1]),
                coerce=int,
                label="Player",
            )
            self.fields[f"sell_{index}"] = forms.DecimalField(
                label="Selling price (£m)",
                required=False,
                decimal_places=1,
                min_value=0,
                max_value=100,
            )
            self.fields[f"owned_{index}"].widget.attrs[
                "onchange"
            ] = f"this.form.elements.sell_{index}.value = ''; this.form.elements.out_1.value = ''; this.form.elements.in_1.value = ''; this.form.elements.out_2.value = ''; this.form.elements.in_2.value = '';"
            self.initial[f"owned_{index}"] = pid
            confirmed_sale = data["confirmed_sales"].get(str(pid))
            self.initial[f"sell_{index}"] = (
                Decimal(confirmed_sale) / 10 if confirmed_sale is not None else None
            )
            if confirmed_sale is None and str(pid) in data["sales"]:
                estimate = Decimal(data["sales"][str(pid)]) / 10
                self.fields[f"sell_{index}"].widget.attrs[
                    "placeholder"
                ] = f"{estimate:.1f}"
            self.squad_rows.append(
                {
                    "player_field": self[f"owned_{index}"],
                    "price_field": self[f"sell_{index}"],
                }
            )
        outgoing_ids = data["ids"]
        if self.is_bound:
            outgoing_ids = [
                int(self.data[f"owned_{index}"])
                for index in range(15)
                if str(self.data.get(f"owned_{index}", "")).isdigit()
                and int(self.data[f"owned_{index}"]) in engine.players
            ]
        selected_horizon = str(self["horizon"].value())
        horizon = (
            int(selected_horizon)
            if selected_horizon in {"3", "4", "5", "6"}
            else data["horizon"]
        )
        self.transfer_start_week = engine.context["decision_gameweek"]
        self.transfer_end_week = min(38, self.transfer_start_week + horizon - 1)
        weeks = list(
            range(self.transfer_start_week, min(39, self.transfer_start_week + 6))
        )
        forecasts = build_player_forecast(
            engine.players.values(),
            engine.fixtures,
            engine.context["scoring_gameweek"],
            teams=engine.bootstrap.get("teams", []),
            season=engine.context["season"],
            decision_gameweek=engine.context["decision_gameweek"],
        ).project(weeks)
        self.transfer_players: list[TransferPlayer] = sorted(
            [
                {
                    "id": pid,
                    "name": engine.name(pid),
                    "position": player["element_type"],
                    "club": engine.club_names.get(player.get("team")) or "—",
                    "points": [forecasts[pid][week] for week in weeks],
                }
                for pid, player in engine.players.items()
            ],
            key=lambda player: player["name"],
        )
        players_by_id = {player["id"]: player for player in self.transfer_players}
        for index in (1, 2):
            if len(data["manual"]) >= index:
                self.initial[f"out_{index}"], self.initial[f"in_{index}"] = data[
                    "manual"
                ][index - 1]
            self.fields[f"out_{index}"] = forms.TypedChoiceField(
                label=f"Move {index}: sell",
                required=False,
                choices=[("", "No transfer")]
                + [
                    (
                        pid,
                        f"{players_by_id[pid]['name']} · {players_by_id[pid]['club']}",
                    )
                    for pid in outgoing_ids
                ],
                coerce=int,
                empty_value=None,
            )
            selected = str(self[f"out_{index}"].value() or "")
            outgoing = players_by_id.get(int(selected)) if selected.isdigit() else None
            position = outgoing["position"] if outgoing else None
            outgoing_points = sum(outgoing["points"][:horizon]) if outgoing else 0
            choices = [
                (
                    "",
                    (
                        "Choose replacement"
                        if outgoing
                        else "Choose a player to sell first"
                    ),
                )
            ]
            for player in self.transfer_players:
                if player["position"] != position:
                    continue
                difference = round(sum(player["points"][:horizon]) - outgoing_points, 1)
                if difference == 0:
                    difference = 0.0
                choices.append(
                    (
                        player["id"],
                        f"{player['name']} · {player['club']} · {difference:+.1f} pts",
                    )
                )
            self.fields[f"in_{index}"] = forms.TypedChoiceField(
                label="Buy",
                required=False,
                choices=choices,
                coerce=int,
                empty_value=None,
            )
        for field in self.fields.values():
            if not isinstance(field.widget, (forms.HiddenInput, forms.CheckboxInput)):
                field.widget.attrs.setdefault(
                    "class", "border border-gray-300 p-2 max-w-full"
                )

    def clean(self):
        from decimal import Decimal

        cleaned = super().clean()
        engine = self.engine
        if (
            cleaned.get("season") != engine.context["season"]
            or cleaned.get("gameweek") != engine.context["decision_gameweek"]
        ):
            raise forms.ValidationError(
                "The deadline has changed. Reload your plan to see the latest options."
            )
        ids = [cleaned.get(f"owned_{index}") for index in range(15)]
        if all(pid is not None for pid in ids):
            try:
                engine.validate_squad(ids, holding=True)
            except ValueError as error:
                raise forms.ValidationError(str(error))
        defaults = engine.inputs()
        baseline = defaults
        if cleaned.get("defaults_token"):
            try:
                baseline = signing.loads(
                    cleaned["defaults_token"], salt="planning-defaults", max_age=86400
                )
                if (
                    baseline["user"] != engine.user.pk
                    or baseline["team"] != engine.team.pk
                ):
                    raise signing.BadSignature("Different manager")
            except (signing.BadSignature, KeyError):
                raise forms.ValidationError(
                    "Reload your plan before changing these estimates."
                ) from None
        overrides = {}
        for field in ("free_transfers", "bank"):
            value = cleaned.get(field)
            converted = (
                int(value * 10) if field == "bank" and value is not None else value
            )
            if value is not None and converted != baseline[field]:
                overrides[field] = value
            else:
                cleaned[field] = (
                    Decimal(defaults[field]) / 10
                    if field == "bank" and defaults[field] is not None
                    else defaults[field]
                )
        cleaned["squad_confirmed"] = True
        sales, price_overrides = {}, {}
        for index, pid in enumerate(ids):
            price = cleaned.get(f"sell_{index}")
            if price is not None and pid in engine.players:
                tenths = int(price * 10)
                if tenths != baseline["sales"].get(str(pid)):
                    market = engine.defaults_service.current_market_price(pid)
                    if market is not None and tenths > market:
                        self.add_error(
                            f"sell_{index}",
                            "Enter the FPL selling price. It must be at or below the purchase price.",
                        )
                    price_overrides[str(pid)] = tenths
            if pid in engine.players:
                sales[str(pid)] = price_overrides.get(
                    str(pid), engine.defaults_service.selling_price(pid)
                )
        cleaned["financial_overrides"] = overrides
        cleaned["price_overrides"] = price_overrides
        moves = []
        for index in (1, 2):
            outgoing, incoming = cleaned.get(f"out_{index}"), cleaned.get(f"in_{index}")
            if bool(outgoing) != bool(incoming):
                self.add_error(
                    f"in_{index}",
                    "Choose both players for this move, or leave both blank.",
                )
            if outgoing and incoming:
                moves.append([outgoing, incoming])
        cleaned["ids"], cleaned["sales"], cleaned["manual"] = ids, sales, moves
        return cleaned
