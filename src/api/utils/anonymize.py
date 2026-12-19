"""
Account "deletion": replace a user's identifying details with an anonymous
identity, keeping the User row so assessments, collaborations and history that
point to it stay intact. Irreversible by design: no link to the old identity is
kept anywhere in the database.
"""

import secrets

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.authtoken.models import Token

from ..models import Assessment, Collaborator, Profile
from .email import email_anonymization

ANONYMIZED_EMAIL = "catchall-{pk}@elinordata.org"

ADJECTIVES = [
    "Agile", "Amber", "Ancient", "Azure", "Bold", "Brave", "Breezy", "Bright",
    "Brisk", "Calm", "Candid", "Careful", "Cheerful", "Clever", "Coastal", "Cool",
    "Coral", "Cosmic", "Crisp", "Curious", "Daring", "Dawn", "Deep", "Eager",
    "Early", "Earnest", "Easy", "Electric", "Elegant", "Even", "Fair", "Fearless",
    "Fleet", "Floral", "Fluent", "Fond", "Free", "Fresh", "Friendly", "Gentle",
    "Gifted", "Glad", "Golden", "Graceful", "Grand", "Green", "Happy", "Hardy",
    "Hidden", "Honest", "Humble", "Jolly", "Joyful", "Keen", "Kind", "Lively",
    "Lucky", "Lunar", "Merry", "Mighty", "Misty", "Modest", "Noble", "Nimble",
    "Patient", "Peaceful", "Playful", "Polite", "Proud", "Quick", "Quiet", "Radiant",
    "Rapid", "Rare", "Ready", "Restful", "Royal", "Rustic", "Sandy", "Serene",
    "Sharp", "Shiny", "Silent", "Silver", "Sincere", "Smart", "Snowy", "Solar",
    "Spry", "Steady", "Stellar", "Sunny", "Swift", "Tidal", "Tranquil", "Upbeat",
    "Vivid", "Warm", "Wise", "Witty", "Zesty",
]

ANIMALS = [
    "Albatross", "Anchovy", "Angelfish", "Badger", "Barracuda", "Beaver", "Bison",
    "Bonobo", "Butterfly", "Capybara", "Caribou", "Cheetah", "Clownfish", "Cormorant",
    "Coyote", "Crab", "Crane", "Cuttlefish", "Dolphin", "Dugong", "Eagle", "Egret",
    "Elephant", "Falcon", "Ferret", "Flamingo", "Fox", "Frigatebird", "Gannet",
    "Gazelle", "Gecko", "Gibbon", "Giraffe", "Goby", "Grouper", "Gull", "Hare",
    "Hawk", "Hedgehog", "Heron", "Hornbill", "Ibis", "Iguana", "Jaguar", "Jellyfish",
    "Kestrel", "Kingfisher", "Koala", "Lemur", "Leopard", "Lionfish", "Lobster",
    "Lynx", "Manatee", "Marlin", "Marmot", "Meerkat", "Mongoose", "Moray", "Narwhal",
    "Nautilus", "Ocelot", "Octopus", "Orca", "Osprey", "Otter", "Owl", "Panda",
    "Pangolin", "Parrotfish", "Pelican", "Penguin", "Petrel", "Puffin", "Quokka",
    "Rabbit", "Ray", "Reindeer", "Salmon", "Sandpiper", "Seahorse", "Seal", "Shark",
    "Shrimp", "Snapper", "Sparrow", "Squid", "Starfish", "Stingray", "Swift", "Tapir",
    "Tern", "Tortoise", "Toucan", "Tuna", "Turtle", "Urchin", "Walrus", "Whale",
    "Wombat", "Wrasse", "Zebra",
]


class AlreadyAnonymized(Exception):
    pass


def _anonymous_identity(user_model):
    """Pick an unused adjective_animal username, adding a number if needed."""
    for attempt in range(50):
        first, last = secrets.choice(ADJECTIVES), secrets.choice(ANIMALS)
        username = f"{first}_{last}".lower()
        if attempt >= 10:
            username = f"{username}_{secrets.randbelow(10000)}"
        if not user_model.objects.filter(username__iexact=username).exists():
            return username, first, last
    raise RuntimeError("Could not generate an unused anonymous username")


def _delete_sessions(user):
    """Session data is encoded, so match the user id after decoding."""
    pk = str(user.pk)
    stale = [
        s.pk
        for s in Session.objects.filter(expire_date__gt=timezone.now())
        if str(s.get_decoded().get("_auth_user_id")) == pk
    ]
    Session.objects.filter(pk__in=stale).delete()


def _snapshot(user):
    """Everything the notification emails need, captured before anonymizing."""
    assessment_ids = list(
        Collaborator.objects.filter(user=user).values_list("assessment_id", flat=True)
    )
    # Lock the admin rows of these assessments before counting admins. Without
    # it, two co-admins deleting at the same moment each see the other as a
    # working admin, and nobody is told the assessment needs a new one. One
    # query in pk order, so concurrent deletions take the locks in the same order.
    list(
        Collaborator.objects.filter(assessment__in=assessment_ids)
        .admins()
        .order_by("pk")
        .select_for_update()
        .values_list("pk", flat=True)
    )
    # Read the user's own roles only now, after the locks: a role change that
    # committed while we waited must count
    collaborations = list(
        Collaborator.objects.filter(user=user)
        .select_related("assessment")
        .order_by("assessment__name")
    )
    assessments = []
    for collab in collaborations:
        assessment = collab.assessment
        others = (
            Collaborator.objects.filter(assessment=assessment)
            .reachable()
            .exclude(user=user)
            .select_related("user")
        )
        other_admins = [c.user.email for c in others if c.role >= Collaborator.ADMIN]
        # Co-admins whose accounts are deleted or inactive don't count
        sole_admin = collab.role >= Collaborator.ADMIN and not other_admins
        assessments.append(
            {
                "id": assessment.pk,
                "name": assessment.name,
                "year": assessment.year,
                "role": collab.get_role_display(),
                "sole_admin": sole_admin,
                # Sole admin: ask the remaining collaborators who will take over.
                # Otherwise: let the other admins know.
                "recipients": (
                    [c.user.email for c in others] if sole_admin else other_admins
                ),
            }
        )
    return {
        "user_id": user.pk,
        "name": user.get_full_name() or user.username,
        "username": user.username,
        "email": user.email,
        "assessments": assessments,
    }


def anonymize_user(user):
    """
    Anonymize `user` in place. Notification emails are sent after the
    transaction commits; a send failure is logged, never rolled back.
    Returns {"sole_admin_assessments": [{"id", "name"}, ...]}.
    """
    User = get_user_model()
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        profile, _ = Profile.objects.get_or_create(user=user)
        if profile.anonymized_on is not None:
            raise AlreadyAnonymized()

        snapshot = _snapshot(user)

        user.email = ANONYMIZED_EMAIL.format(pk=user.pk)
        user.set_unusable_password()
        user.is_active = False
        user.last_login = None
        # Another account being deleted at the same moment can claim the same
        # name between the check and the save; pick again if so.
        for attempt in range(5):
            username, first, last = _anonymous_identity(User)
            user.username = username
            user.first_name = first
            user.last_name = last
            try:
                with transaction.atomic():
                    user.save()
                break
            except IntegrityError:
                if attempt == 4:
                    raise

        # Re-fetch: the post_save signal on User saves the profile too
        profile = Profile.objects.get(user=user)
        profile.affiliation = None
        profile.anonymized_on = timezone.now()
        profile.updated_by = user
        profile.save()

        EmailAddress.objects.filter(user=user).delete()
        Token.objects.filter(user=user).delete()
        SocialAccount.objects.filter(user=user).delete()
        _delete_sessions(user)
        Assessment.objects.filter(checkout=user).update(checkout=None)
        # Collaborator rows are kept on purpose: deleting them would fire the
        # "removed as collaborator" emails, and they record past contributions.

        snapshot["anonymous_name"] = f"{first} {last}"
        # robust: the account is already gone, so an error here must not turn the
        # response into a 500
        transaction.on_commit(lambda: email_anonymization(snapshot), robust=True)

    return {
        "sole_admin_assessments": [
            {"id": a["id"], "name": a["name"]}
            for a in snapshot["assessments"]
            if a["sole_admin"]
        ]
    }
