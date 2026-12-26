import json
import os
import time as time_module
from calendar import Calendar, SUNDAY
from collections import defaultdict, namedtuple
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from functools import partial
from operator import attrgetter, itemgetter

import structlog
from django import forms
from django.conf import settings
from django.contrib.auth.context_processors import PermWrapper
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import (
    BooleanField, Case, Count, Exists, F, FloatField, IntegerField, Max, Min, OuterRef, Q, Subquery, Sum, Value, When,
    prefetch_related_objects,
)
from django.db.models.expressions import CombinedExpression
from django.db.models.functions import Coalesce
from django.db.models.query import Prefetch
from django.http import Http404, HttpResponse, HttpResponseForbidden, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.template.defaultfilters import date as date_filter, floatformat
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.functional import cached_property
from django.utils.html import _json_script_escapes, escape, format_html
from django.utils.safestring import mark_safe
from django.utils.timezone import make_aware
from django.utils.translation import gettext as _, gettext_lazy
from django.views.generic import FormView, ListView, TemplateView, View
from django.views.generic.detail import DetailView, SingleObjectMixin
from django.views.generic.edit import CreateView, UpdateView
from django.views.generic.list import BaseListView
from icalendar import Calendar as ICalendar, Event
from reversion import revisions


from judge.comments import CommentedDetailView
from judge.contest_format import ICPCContestFormat
from judge.forms import ContestAnnouncementForm, ContestCloneForm, ContestDownloadDataForm, ContestForm, \
    ProposeContestProblemFormSet
from judge.models import Contest, ContestAnnouncement, ContestMoss, ContestParticipation, ContestProblem, \
    ContestSubmission, ContestTag, Language, Organization, Problem, ProblemClarification, Profile, Solution, Submission
from judge.ratings import RATING_CLASS, RATING_LEVELS, RATING_VALUES
from judge.tasks import on_new_contest, prepare_contest_data, rescore_contest, rescore_problem, run_moss
from judge.utils.celery import redirect_to_task_status, task_status_by_id, task_status_url_by_id
from judge.utils.cms import parse_csv_ranking
from judge.utils.infinite_paginator import InfinitePaginationMixin
from judge.utils.opengraph import generate_opengraph
from judge.utils.pdfoid import PDF_RENDERING_ENABLED, get_contest_pdf_basename, render_pdf
from judge.utils.problems import _get_result_data, blocked_editorial_problem_ids, user_attempted_ids, \
    user_completed_ids
from judge.utils.raw_sql import use_straight_join
from judge.utils.stats import get_bar_chart, get_pie_chart, get_stacked_bar_chart
from judge.utils.views import SingleObjectFormView, TitleMixin, \
    add_file_response, generic_message, paginate_query_context
from judge.views.submission import submission_related

__all__ = ['ContestList', 'ContestDetail', 'ContestRanking', 'ContestJoin', 'ContestLeave', 'ContestCalendar',
           'ContestClone', 'ContestStats', 'ContestMossView', 'ContestMossDelete',
           'ContestBalloons', 'ContestParticipationDisqualify',
           'ContestProblemMakePublic', 'ContestProblemSetSource']

logger = structlog.get_logger(__name__)


def _find_contest(request, key, private_check=True):
    try:
        contest = Contest.objects.get(key=key)
        if private_check and not contest.is_accessible_by(request.user):
            raise ObjectDoesNotExist()
    except ObjectDoesNotExist:
        logger.info('contest not found or inaccessible', contest_key=key, user_id=request.user.id)
        return generic_message(request, _('No such contest'),
                               _('Could not find a contest with the key "%s".') % key, status=404), False
    return contest, True


class ContestListMixin(object):
    hide_private_contests = False

    def get_queryset(self):
        if self.hide_private_contests is not None:
            if 'hide_private_contests' in self.request.GET:
                self.hide_private_contests = self.request.session['hide_private_contests'] \
                                           = self.request.GET.get('hide_private_contests').lower() == 'true'
            else:
                self.hide_private_contests = self.request.session.get('hide_private_contests', False)

        queryset = Contest.get_visible_contests(self.request.user)
        if self.hide_private_contests:
            queryset = queryset.filter(is_organization_private=False)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['hide_private_contests'] = self.hide_private_contests
        return context


class ContestList(InfinitePaginationMixin, TitleMixin, ContestListMixin, ListView):
    model = Contest
    paginate_by = 20
    template_name = 'contest/list.html'
    title = gettext_lazy('Contests')
    context_object_name = 'past_contests'

    @cached_property
    def _now(self):
        return timezone.now()

    def _get_queryset(self):
        queryset = super().get_queryset().select_related('organization')
        if self.request.user.is_authenticated:
            user_id = self.request.profile.id
            authors_exists = Contest.authors.through.objects.filter(contest_id=OuterRef('pk'), profile_id=user_id)
            curators_exists = Contest.curators.through.objects.filter(contest_id=OuterRef('pk'), profile_id=user_id)
            testers_exists = Contest.testers.through.objects.filter(contest_id=OuterRef('pk'), profile_id=user_id)
            queryset = queryset.annotate(
                has_author=Exists(authors_exists),
                has_curator=Exists(curators_exists) | Contest.q_organization_admin(user_id),
                has_tester=Exists(testers_exists),
            )
        return queryset

    def _setup_filters(self):
        self.search_query = None
        self.selected_tags = [tag for tag in self.request.GET.getlist('tag') if tag]
        if 'search' in self.request.GET:
            self.search_query = ' '.join(self.request.GET.getlist('search')).strip()

    def _apply_filters(self, queryset):
        if self.search_query:
            queryset = queryset.filter(Q(key__icontains=self.search_query) | Q(name__icontains=self.search_query))
        if self.selected_tags:
            queryset = queryset.filter(tags__name__in=self.selected_tags).distinct()
        return queryset

    def get_queryset(self):
        self._setup_filters()
        query_set = self._get_queryset().order_by('-end_time', '-key').filter(end_time__lt=self._now)
        return self._apply_filters(query_set)

    def get_paginator(self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs):
        return super().get_paginator(queryset, per_page, orphans, allow_empty_first_page,
                                     count=self.get_queryset().values('id').count(), **kwargs)

    def _populate_solved_counts(self, contests):
        contest_ids = [contest.id for contest in contests]
        total_counts = dict(
            ContestProblem.objects
            .filter(contest_id__in=contest_ids)
            .order_by()
            .values('contest_id')
            .annotate(total=Count('id'))
            .values_list('contest_id', 'total'),
        )
        solved_counts = dict(
            ContestProblem.objects
            .filter(
                contest_id__in=contest_ids,
                problem_id__in=user_completed_ids(self.request.profile),
            )
            .order_by()
            .values('contest_id')
            .annotate(solved=Count('id'))
            .values_list('contest_id', 'solved'),
        )

        for contest in contests:
            if contest.id not in total_counts:
                continue
            contest.total_count = total_counts[contest.id]
            if not contest.should_hide_result(self.request.user, self.request.participation):
                contest.solved_count = solved_counts.get(contest.id, 0)

    def get_context_data(self, **kwargs):
        context = super(ContestList, self).get_context_data(**kwargs)
        past_contests = list(context['past_contests'])
        current_and_future = list(self._get_queryset().exclude(end_time__lt=self._now))
        all_contests = past_contests + current_and_future

        is_authenticated = self.request.user.is_authenticated

        prefetches = ['tags']
        if is_authenticated:
            prefetches.extend([
                Prefetch(
                    'users',
                    queryset=ContestParticipation.objects.filter(
                        user=self.request.profile,
                        virtual=ContestParticipation.LIVE,
                    ),
                    to_attr='live_participations',
                ),
            ])

        prefetch_related_objects(all_contests, *prefetches)

        present, active, future = [], [], []
        finished = set()
        for contest in current_and_future:
            if contest.start_time > self._now:
                future.append(contest)
            else:
                present.append(contest)

        for contest in all_contests:
            contest.solved_count = None
            contest.total_count = None

        if is_authenticated:
            started_contests = [contest for contest in all_contests if contest.start_time <= self._now]
            self._populate_solved_counts(started_contests)

            for contest in list(present):
                if contest.live_participations:
                    participation = contest.live_participations[0]
                    participation.contest = contest
                    if participation.ended:
                        finished.add(contest.key)
                    else:
                        active.append(participation)
                        present.remove(contest)

        active.sort(key=attrgetter('end_time', 'contest.key'))
        present.sort(key=attrgetter('end_time', 'key'))
        future.sort(key=attrgetter('start_time'))
        context['active_participations'] = active
        context['current_contests'] = present
        context['future_contests'] = future
        context['finished_contests'] = finished
        context['now'] = self._now
        context['first_page_href'] = '.'
        context['page_suffix'] = '#past-contests'
        context['search_query'] = self.search_query
        past_contest_ids = self._get_queryset().filter(end_time__lt=self._now).values('id')
        context['contest_tags'] = ContestTag.objects.filter(contests__in=past_contest_ids).distinct().order_by('name')
        context['selected_tags'] = self.selected_tags
        context.update(paginate_query_context(self.request))
        return context


class PrivateContestError(PermissionDenied):
    def __init__(self, name, is_private, is_organization_private, org):
        self.name = name
        self.is_private = is_private
        self.is_organization_private = is_organization_private
        self.org = org


class ContestMixin(object):
    context_object_name = 'contest'
    model = Contest
    slug_field = 'key'
    slug_url_kwarg = 'contest'

    @cached_property
    def is_in_contest(self):
        return self.object.is_in_contest(self.request.user)

    @cached_property
    def is_editor(self):
        if not self.request.user.is_authenticated:
            return False
        return self.request.profile.id in self.object.editor_ids

    @cached_property
    def is_tester(self):
        if not self.request.user.is_authenticated:
            return False
        return self.request.profile.id in self.object.tester_ids

    @cached_property
    def can_edit(self):
        return self.object.is_editable_by(self.request.user)

    @cached_property
    def can_view_all_problems(self):
        return self.is_in_contest or self.is_editor or self.is_tester or self.request.user.is_superuser or \
            not Problem.objects.filter(contests__contest=self.object, is_public=False).exists()

    def get_context_data(self, **kwargs):
        context = super(ContestMixin, self).get_context_data(**kwargs)
        if self.request.user.is_authenticated:
            try:
                context['live_participation'] = (
                    self.request.profile.contest_history.get(
                        contest=self.object,
                        virtual=ContestParticipation.LIVE,
                    )
                )
            except ContestParticipation.DoesNotExist:
                logger.debug('contest live participation not found', contest_key=self.object.key,
                             user_id=self.request.user.id)
                context['live_participation'] = None
                context['has_joined'] = False
            else:
                context['has_joined'] = True
        else:
            context['live_participation'] = None
            context['has_joined'] = False

        context['now'] = self.object._now
        context['is_in_contest'] = self.is_in_contest
        context['is_editor'] = self.is_editor
        context['is_tester'] = self.is_tester
        context['can_edit'] = self.can_edit

        if not self.object.og_image or not self.object.summary:
            metadata = generate_opengraph('generated-meta-contest:%d' % self.object.id,
                                          self.object.description, 'contest')
        context['meta_description'] = self.object.summary or metadata[0]
        context['og_image'] = self.object.og_image or metadata[1]
        context['has_moss_api_key'] = settings.MOSS_API_KEY is not None
        context['logo_override_image'] = self.object.logo_override_image
        if not context['logo_override_image'] and self.object.organization:
            context['logo_override_image'] = self.object.organization.logo_override_image

        context['is_ICPC_format'] = (self.object.format.name == ICPCContestFormat.name)
        return context

    def get_object(self, queryset=None):
        contest = super(ContestMixin, self).get_object(queryset)

        profile = self.request.profile
        if (profile is not None and
                ContestParticipation.objects.filter(id=profile.current_contest_id, contest_id=contest.id).exists()):
            return contest

        try:
            contest.access_check(self.request.user)
        except Contest.PrivateContest:
            raise PrivateContestError(contest.name, contest.is_private, contest.is_organization_private,
                                      contest.organization)
        except Contest.Inaccessible:
            raise Http404()
        else:
            return contest

    def dispatch(self, request, *args, **kwargs):
        try:
            return super(ContestMixin, self).dispatch(request, *args, **kwargs)
        except Http404:
            key = kwargs.get(self.slug_url_kwarg, None)
            logger.info('contest not found or inaccessible', contest_key=key, user_id=request.user.id,
                        path=request.path)
            if key:
                return generic_message(request, _('No such contest'),
                                       _('Could not find a contest with the key "%s".') % key)
            else:
                return generic_message(request, _('No such contest'),
                                       _('Could not find such contest.'))
        except PrivateContestError as e:
            logger.warning('contest access denied', contest_key=kwargs.get(self.slug_url_kwarg),
                           user_id=request.user.id, reason='private', is_private=e.is_private,
                           is_organization_private=e.is_organization_private)
            return render(request, 'contest/private.html', {
                'error': e, 'title': _('Access to contest "%s" denied') % e.name,
            }, status=403)
        except PermissionDenied as e:
            logger.warning('contest permission denied', contest_key=kwargs.get(self.slug_url_kwarg),
                           user_id=request.user.id, reason=str(e), path=request.path)
            return generic_message(request, _('Permission denied'), e)

    def show_entry_form(self, form=None):
        contest = self.object
        return render(self.request, 'contest/access_code.html', {
            'form': form or ContestEntryForm(),
            'contest': contest,
            'title': contest.name,
            'needs_terms': bool(not self.can_edit and contest.terms),
            'needs_access_code': bool(not self.can_edit and contest.access_code),
        })

    def handle_entry_post(self, request, action):
        contest = self.object
        form = ContestEntryForm(request.POST)
        if not form.is_valid():
            logger.warning('contest entry rejected', contest_key=contest.key, user_id=request.user.id,
                           reason='invalid_form')
            return self.show_entry_form(form)
        if not self.can_edit and contest.terms and not form.cleaned_data.get('terms_agreed'):
            logger.info('contest entry rejected', contest_key=contest.key, user_id=request.user.id,
                        reason='terms_not_agreed')
            form.add_error('terms_agreed', _('You must agree to the terms to continue.'))
            return self.show_entry_form(form)
        if not self.can_edit and contest.access_code and \
                form.cleaned_data.get('access_code') != contest.access_code:
            logger.warning('contest entry rejected', contest_key=contest.key, user_id=request.user.id,
                           reason='wrong_access_code')
            form.add_error('access_code', _('Wrong access code.'))
            return self.show_entry_form(form)
        return action(request)


class ContestDetail(ContestMixin, TitleMixin, CommentedDetailView):
    template_name = 'contest/contest.html'

    def is_comment_locked(self):
        if self.object.use_clarifications:
            now = timezone.now()
            if self.is_in_contest or (self.object.start_time <= now and now <= self.object.end_time):
                return True

        return super(ContestDetail, self).is_comment_locked()

    def get_comment_page(self):
        return 'c:%s' % self.object.key

    def get_title(self):
        return self.object.name

    def get_context_data(self, **kwargs):
        context = super(ContestDetail, self).get_context_data(**kwargs)
        context['can_view_all_problems'] = self.can_view_all_problems
        context['contest_problems'] = Problem.objects.filter(contests__contest=self.object) \
            .order_by('contests__order').defer('description') \
            .annotate(has_public_editorial=Case(
                When(solution__is_public=True, solution__publish_on__lte=timezone.now(), then=True),
                default=False,
                output_field=BooleanField(),
            )) \
            .add_i18n_name(self.request.LANGUAGE_CODE)

        # convert to problem points in contest instead of actual points
        points_list = list(self.object.contest_problems.values_list('points').order_by('order'))
        for idx, p in enumerate(context['contest_problems']):
            p.points = points_list[idx][0]

        blocked_problem_ids = blocked_editorial_problem_ids(
            self.request.profile if self.request.user.is_authenticated else None,
        )
        context['blocked_editorial_problem_ids'] = blocked_problem_ids

        context['metadata'] = {
            'has_public_editorials': any(
                problem.is_public and problem.has_public_editorial and problem.id not in blocked_problem_ids
                for problem in context['contest_problems']
            ) if self.object.ended and not self.is_in_contest else False,
        }
        context['metadata'].update(
            **self.object.contest_problems
            .annotate(
                partials_enabled=F('partial').bitand(F('problem__partial')),
                pretests_enabled=F('is_pretested').bitand(F('contest__run_pretests_only')),
            )
            .aggregate(
                has_partials=Sum('partials_enabled', output_field=BooleanField()),
                has_pretests=Sum('pretests_enabled', output_field=BooleanField()),
                has_submission_cap=Sum('max_submissions'),
                problem_count=Count('id'),
            ),
        )

        clarifications = ProblemClarification.objects.filter(problem__in=self.object.problems.all())
        context['has_clarifications'] = clarifications.count() > 0
        context['clarifications'] = clarifications.order_by('-date')
        announcements = ContestAnnouncement.objects.filter(contest=self.object)
        context['has_announcements'] = announcements.count() > 0
        context['announcements'] = announcements.order_by('-date')
        context['can_announce'] = self.object.is_editable_by(self.request.user)

        authenticated = self.request.user.is_authenticated
        context['completed_problem_ids'] = user_completed_ids(self.request.profile) if authenticated else []
        context['attempted_problem_ids'] = user_attempted_ids(self.request.profile) if authenticated else []
        context['result_hidden'] = self.object.should_hide_result(self.request.user, self.request.participation)

        context['can_download_data'] = bool(settings.DMOJ_CONTEST_DATA_DOWNLOAD)

        return context


class ContestComments(ContestMixin, CommentedDetailView):
    template_name = 'contest/comments-tab.html'
    skip_comment_list = False

    def is_comment_locked(self):
        if self.object.use_clarifications:
            now = timezone.now()
            if self.is_in_contest or (self.object.start_time <= now and now <= self.object.end_time):
                return True

        return super(ContestComments, self).is_comment_locked()

    def get_comment_page(self):
        return 'c:%s' % self.object.key


class ContestAllProblems(ContestMixin, TitleMixin, DetailView):
    template_name = 'contest/contest-all-problems.html'

    def get_title(self):
        return self.object.name

    def get_context_data(self, **kwargs):
        context = super(ContestAllProblems, self).get_context_data(**kwargs)

        if not self.can_view_all_problems:
            raise Http404()

        context['contest_problems'] = Problem.objects.filter(contests__contest=self.object) \
            .order_by('contests__order') \
            .add_i18n_name(self.request.LANGUAGE_CODE) \
            .add_i18n_description(self.request.LANGUAGE_CODE)

        # convert to problem points in contest instead of actual points
        points_list = list(self.object.contest_problems.values_list('points').order_by('order'))
        for idx, p in enumerate(context['contest_problems']):
            p.points = points_list[idx][0]

        authenticated = self.request.user.is_authenticated
        context['completed_problem_ids'] = user_completed_ids(self.request.profile) if authenticated else []
        context['attempted_problem_ids'] = user_attempted_ids(self.request.profile) if authenticated else []
        context['result_hidden'] = self.object.should_hide_result(self.request.user, self.request.participation)

        context['has_pdf_render'] = PDF_RENDERING_ENABLED

        return context


def get_contest_problems_for_print(contest, language):
    problems = Problem.objects.filter(contests__contest=contest) \
        .order_by('contests__order') \
        .add_i18n_name(language) \
        .add_i18n_description(language)
    return [{
        'problem': problem,
        'problem_name': problem.i18n_name,
        'description': problem.i18n_description,
    } for problem in problems]


class ContestAllProblemsRaw(ContestMixin, TitleMixin, DetailView):
    template_name = 'contest/all-problems-raw.html'

    def get_title(self):
        return self.object.name

    def get_context_data(self, **kwargs):
        context = super(ContestAllProblemsRaw, self).get_context_data(**kwargs)

        if not self.can_view_all_problems:
            raise Http404()

        context['problems_data'] = get_contest_problems_for_print(self.object, self.request.LANGUAGE_CODE)
        context['url'] = self.request.build_absolute_uri()
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        with translation.override(settings.LANGUAGE_CODE):
            return self.render_to_response(self.get_context_data(
                object=self.object,
            ))


class ContestAllProblemsPdf(ContestMixin, SingleObjectMixin, View):
    logger = structlog.get_logger('judge.problem.pdf')
    languages = set(map(itemgetter(0), settings.LANGUAGES))

    def get(self, request, *args, **kwargs):
        if not PDF_RENDERING_ENABLED:
            raise Http404()

        language = kwargs.get('language', self.request.LANGUAGE_CODE)
        if language not in self.languages:
            self.logger.warning('contest pdf rejected', contest_key=kwargs.get(self.slug_url_kwarg),
                                language=language, reason='unknown_language')
            raise Http404()

        self.object = contest = self.get_object()
        if not self.can_view_all_problems:
            self.logger.warning('contest pdf rejected', contest_key=contest.key, user_id=request.user.id,
                                reason='cannot_view_all_problems')
            raise Http404()

        pdf_basename = get_contest_pdf_basename(contest.id, language)

        def render_contest_pdf():
            self.logger.info('rendering contest pdf', language=language, contest_key=contest.key)
            start = time_module.monotonic()

            try:
                with translation.override(language):
                    pdf = render_pdf(
                        html=get_template('contest/all-problems-raw.html').render({
                            'contest': contest,
                            'problems_data': get_contest_problems_for_print(contest, language),
                            'url': request.build_absolute_uri(),
                        }).replace('"//', '"https://').replace("'//", "'https://"),
                        title=contest.name,
                    )
            except Exception:
                self.logger.exception('contest pdf render failed', language=language, contest_key=contest.key,
                                      duration_ms=round((time_module.monotonic() - start) * 1000, 1))
                raise
            self.logger.info('contest pdf rendered', language=language, contest_key=contest.key,
                             size_bytes=len(pdf), duration_ms=round((time_module.monotonic() - start) * 1000, 1))
            return pdf

        response = HttpResponse()
        response['Content-Type'] = 'application/pdf'
        response['Content-Disposition'] = f'inline; filename={contest.key}.{language}.pdf'

        if settings.DMOJ_PDF_PROBLEM_CACHE:
            pdf_filename = os.path.join(settings.DMOJ_PDF_PROBLEM_CACHE, pdf_basename)
            if not os.path.exists(pdf_filename):
                with open(pdf_filename, 'wb') as f:
                    f.write(render_contest_pdf())

            if settings.DMOJ_PDF_PROBLEM_INTERNAL:
                url_path = f'{settings.DMOJ_PDF_PROBLEM_INTERNAL}/{pdf_basename}'
            else:
                url_path = None

            add_file_response(request, response, url_path, pdf_filename)
        else:
            response.content = render_contest_pdf()

        return response


class ContestClone(ContestMixin, PermissionRequiredMixin, TitleMixin, SingleObjectFormView):
    title = gettext_lazy('Clone Contest')
    template_name = 'contest/clone.html'
    form_class = ContestCloneForm
    permission_required = 'judge.clone_contest'
    permission_denied_message = _('You are not allowed to clone contests.')

    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not contest.is_editable_by(self.request.user):
            logger.warning('contest clone denied', contest_key=contest.key, user_id=self.request.user.id,
                           reason='not_editable')
            raise PermissionDenied(_('You are not allowed to edit this contest.'))
        return contest

    def form_valid(self, form):
        contest = self.object

        # Using list() to force QuerySets evaluation, as `contest.pk = None` affects these queries
        tags = list(contest.tags.all())
        organization = contest.organization
        private_contestants = list(contest.private_contestants.all())
        view_contest_scoreboard = list(contest.view_contest_scoreboard.all())
        contest_problems = list(contest.contest_problems.all()) if form.cleaned_data['copy_problems'] else []
        old_key = contest.key

        contest.pk = None
        contest.is_visible = False
        contest.user_count = 0
        contest.virtual_count = 0
        contest.locked_after = None
        contest.key = form.cleaned_data['key']
        with revisions.create_revision(atomic=True):
            contest.save()
            contest.tags.set(tags)
            contest.organization = organization
            contest.private_contestants.set(private_contestants)
            contest.view_contest_scoreboard.set(view_contest_scoreboard)
            contest.authors.add(self.request.profile)

            for problem in contest_problems:
                problem.contest = contest
                problem.pk = None
            ContestProblem.objects.bulk_create(contest_problems)

            revisions.set_user(self.request.user)
            revisions.set_comment(_('Cloned contest from %s') % old_key)

        logger.info('contest cloned', source_contest_key=old_key, contest_key=contest.key, contest_id=contest.id,
                    user_id=self.request.user.id, problem_count=len(contest_problems))

        return HttpResponseRedirect(reverse('contest_edit', args=(contest.key,)))


class ContestAnnounce(ContestMixin, TitleMixin, SingleObjectFormView):
    title = gettext_lazy('Create contest announcement')
    template_name = 'contest/create-announcement.html'
    form_class = ContestAnnouncementForm

    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not contest.is_editable_by(self.request.user):
            logger.warning('contest announcement denied', contest_key=contest.key, user_id=self.request.user.id,
                           reason='not_editable')
            raise PermissionDenied(_('You are not allowed to edit this contest.'))
        return contest

    def form_valid(self, form):
        contest = self.object

        announcement = form.save(commit=False)
        announcement.contest = contest
        announcement.save()
        logger.info('contest announcement created', contest_key=contest.key, announcement_id=announcement.id,
                    user_id=self.request.user.id)

        return HttpResponseRedirect(reverse('contest_view', args=(contest.key,)))


class ContestEntryForm(forms.Form):
    terms_agreed = forms.BooleanField(required=False, label=_('I agree to the terms and conditions'))
    access_code = forms.CharField(max_length=255, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['access_code'].widget.attrs.update({'autocomplete': 'off'})


class ContestRegister(LoginRequiredMixin, ContestMixin, SingleObjectMixin, View):
    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.show_entry_form()

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.handle_entry_post(request, self.register_contest)

    def register_contest(self, request):
        if self.is_editor or self.is_tester:
            logger.info('contest registration rejected', contest_key=self.object.key, user_id=request.user.id,
                        reason='editor_or_tester')
            return generic_message(request, _('Cannot register'),
                                   _('You cannot register for this contest.'))
        contest = self.object
        profile = request.profile

        if not request.user.is_superuser and contest.banned_users.filter(id=profile.id).exists():
            logger.warning('contest registration rejected', contest_key=contest.key, user_id=request.user.id,
                           reason='banned')
            return generic_message(request, _('Banned from joining'),
                                   _('You have been declared persona non grata for this contest. '
                                     'You are permanently barred from joining this contest.'))

        if not contest.require_registration:
            logger.info('contest registration rejected', contest_key=contest.key, user_id=request.user.id,
                        reason='registration_not_required')
            return generic_message(request, _('Cannot register'),
                                   _('Registration is not required for this contest.'))

        if not contest.can_register:
            logger.info('contest registration rejected', contest_key=contest.key, user_id=request.user.id,
                        reason='registration_closed')
            return generic_message(request, _('Cannot register'),
                                   _('You cannot register for this contest now.'))

        if contest.ended:
            logger.info('contest registration rejected', contest_key=contest.key, user_id=request.user.id,
                        reason='ended')
            return generic_message(request, _('Contest has ended'),
                                   _('"%s" has ended.') % contest.name)
        else:
            try:
                ContestParticipation.objects.get(
                    contest=contest, user=profile, virtual=0,
                )
            except ContestParticipation.DoesNotExist:
                participation = ContestParticipation.objects.create(
                    contest=contest, user=profile, virtual=0,
                    real_start=datetime(1970, 1, 1, tzinfo=dt_timezone.utc),
                )
                logger.info('contest registered', contest_key=contest.key, user_id=request.user.id,
                            participation_id=participation.id)
            else:
                logger.info('contest registration rejected', contest_key=contest.key, user_id=request.user.id,
                            reason='already_registered')
                return generic_message(request, _('Already registered'),
                                       _('You have already registered for this contest.'))

        contest._updating_stats_only = True
        contest.update_user_count()
        return HttpResponseRedirect(reverse('contest_view', args=(contest.key,)))


class ContestJoin(LoginRequiredMixin, ContestMixin, SingleObjectMixin, View):
    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.show_entry_form()

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.handle_entry_post(request, self.join_contest)

    def join_contest(self, request):
        contest = self.object
        can_only_spectate = self.is_editor or self.is_tester

        if not contest.can_join and not can_only_spectate:
            logger.info('contest join rejected', contest_key=contest.key, user_id=request.user.id,
                        reason='not_ongoing')
            return generic_message(request, _('Contest not ongoing'),
                                   _('"%s" is not currently ongoing.') % contest.name)

        profile = request.profile

        if not request.user.is_superuser and contest.banned_users.filter(id=profile.id).exists():
            logger.warning('contest join rejected', contest_key=contest.key, user_id=request.user.id,
                           reason='banned')
            return generic_message(request, _('Banned from joining'),
                                   _('You have been declared persona non grata for this contest. '
                                     'You are permanently barred from joining this contest.'))

        # Conditions for joining a contest:
        #   - If contest has ended, allow virtual joining iff:
        #       - contest.disallow_virtual is False
        #   - If contest is ongoing, allow joining iff:
        #       - Not editor or tester
        #       - Registered if registration windows has ended
        #   - Editors/Testers can only spectate live contests

        if contest.ended:
            if contest.disallow_virtual:
                logger.info('contest join rejected', contest_key=contest.key, user_id=request.user.id,
                            reason='virtual_disallowed')
                return generic_message(request, _('Virtual joining not allowed'),
                                       _('Virtual joining is not allowed for this contest.'))

            while True:
                virtual_id = max((ContestParticipation.objects.filter(contest=contest, user=profile)
                                  .aggregate(virtual_id=Max('virtual'))['virtual_id'] or 0) + 1, 1)
                try:
                    participation = ContestParticipation.objects.create(
                        contest=contest, user=profile, virtual=virtual_id,
                        real_start=timezone.now(),
                    )
                # There is obviously a race condition here, so we keep trying until we win the race.
                except IntegrityError:
                    logger.debug('contest virtual join race, retrying', contest_key=contest.key,
                                 user_id=request.user.id, virtual_id=virtual_id)
                else:
                    break
        else:
            SPECTATE = ContestParticipation.SPECTATE
            LIVE = ContestParticipation.LIVE
            try:
                participation = ContestParticipation.objects.get(
                    contest=contest, user=profile, virtual=(SPECTATE if can_only_spectate else LIVE),
                )
            except ContestParticipation.DoesNotExist:
                if contest.require_registration and not contest.can_register and not can_only_spectate:
                    logger.info('contest join rejected', contest_key=contest.key, user_id=request.user.id,
                                reason='not_registered')
                    return generic_message(request, _('Not registered'),
                                           _('You are not registered for this contest.'))

                participation = ContestParticipation.objects.create(
                    contest=contest, user=profile, virtual=(SPECTATE if can_only_spectate else LIVE),
                    real_start=timezone.now(),
                )
            else:
                if participation.pre_registered:
                    # Pre-registered. First time joining.
                    participation.real_start = timezone.now()
                    participation.save()

                if participation.ended:
                    participation = ContestParticipation.objects.get_or_create(
                        contest=contest, user=profile, virtual=SPECTATE,
                        defaults={'real_start': timezone.now()},
                    )[0]

        profile.current_contest = participation
        profile.save()
        if participation.spectate:
            join_type = 'spectate'
        elif participation.virtual > 0:
            join_type = 'virtual'
        else:
            join_type = 'live'
        logger.info('contest joined', contest_key=contest.key, user_id=request.user.id,
                    participation_id=participation.id, join_type=join_type, virtual=participation.virtual)
        contest._updating_stats_only = True
        contest.update_user_count()
        return HttpResponseRedirect(reverse('contest_view', args=(contest.key,)))


class ContestLeave(LoginRequiredMixin, ContestMixin, SingleObjectMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if request.method != 'POST':
            logger.warning('contest leave rejected', contest_key=kwargs.get(self.slug_url_kwarg),
                           user_id=request.user.id, reason='not_post')
            return HttpResponseForbidden()

        return super(ContestLeave, self).dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        contest = self.get_object()

        profile = request.profile
        if profile.current_contest is None or profile.current_contest.contest_id != contest.id:
            logger.info('contest leave rejected', contest_key=contest.key, user_id=request.user.id,
                        reason='not_in_contest')
            return generic_message(request, _('No such contest'),
                                   _('You are not in contest "%s".') % contest.key, 404)

        participation_id = profile.current_contest_id
        profile.remove_contest()
        logger.info('contest left', contest_key=contest.key, user_id=request.user.id,
                    participation_id=participation_id)
        return HttpResponseRedirect(reverse('contest_view', args=(contest.key,)))


ContestDay = namedtuple('ContestDay', 'date is_pad is_today starts ends oneday')


class ContestCalendar(TitleMixin, ContestListMixin, TemplateView):
    firstweekday = SUNDAY
    template_name = 'contest/calendar.html'

    def get(self, request, *args, **kwargs):
        try:
            self.year = int(kwargs['year'])
            self.month = int(kwargs['month'])
        except (KeyError, ValueError):
            raise ImproperlyConfigured('ContestCalendar requires integer year and month')
        self.today = timezone.now().date()
        return self.render()

    def render(self):
        context = self.get_context_data()
        return self.render_to_response(context)

    def get_contest_data(self, start, end):
        end += timedelta(days=1)
        contests = self.get_queryset().filter(Q(start_time__gte=start, start_time__lt=end) |
                                              Q(end_time__gte=start, end_time__lt=end))
        starts, ends, oneday = (defaultdict(list) for i in range(3))
        for contest in contests:
            start_date = timezone.localtime(contest.start_time).date()
            end_date = timezone.localtime(contest.end_time - timedelta(seconds=1)).date()
            if start_date == end_date:
                oneday[start_date].append(contest)
            else:
                starts[start_date].append(contest)
                ends[end_date].append(contest)
        return starts, ends, oneday

    def get_table(self):
        calendar = Calendar(self.firstweekday).monthdatescalendar(self.year, self.month)
        starts, ends, oneday = self.get_contest_data(make_aware(datetime.combine(calendar[0][0], time.min)),
                                                     make_aware(datetime.combine(calendar[-1][-1], time.min)))
        return [[ContestDay(
            date=date, is_pad=date.month != self.month,
            is_today=date == self.today, starts=starts[date], ends=ends[date], oneday=oneday[date],
        ) for date in week] for week in calendar]

    def get_context_data(self, **kwargs):
        context = super(ContestCalendar, self).get_context_data(**kwargs)

        try:
            month = date(self.year, self.month, 1)
        except ValueError:
            raise Http404()
        else:
            context['title'] = _('Contests in %(month)s') % {'month': date_filter(month, _('F Y'))}

        dates = Contest.objects.aggregate(min=Min('start_time'), max=Max('end_time'))
        min_month = (self.today.year, self.today.month)
        if dates['min'] is not None:
            min_month = dates['min'].year, dates['min'].month
        max_month = (self.today.year, self.today.month)
        if dates['max'] is not None:
            max_month = max((dates['max'].year, dates['max'].month), (self.today.year, self.today.month))

        month = (self.year, self.month)
        if month < min_month or month > max_month:
            # 404 is valid because it merely declares the lack of existence, without any reason
            raise Http404()

        context['now'] = timezone.now()
        context['calendar'] = self.get_table()
        context['curr_month'] = date(self.year, self.month, 1)

        if month > min_month:
            context['prev_month'] = date(self.year - (self.month == 1), 12 if self.month == 1 else self.month - 1, 1)
        else:
            context['prev_month'] = None

        if month < max_month:
            context['next_month'] = date(self.year + (self.month == 12), 1 if self.month == 12 else self.month + 1, 1)
        else:
            context['next_month'] = None
        return context


class ContestICal(TitleMixin, ContestListMixin, BaseListView):
    def generate_ical(self):
        cal = ICalendar()
        cal.add('prodid', '-//DMOJ//NONSGML Contests Calendar//')
        cal.add('version', '2.0')

        now = timezone.now().astimezone(dt_timezone.utc)
        domain = self.request.get_host()
        for contest in self.get_queryset():
            event = Event()
            event.add('uid', f'contest-{contest.key}@{domain}')
            event.add('summary', contest.name)
            event.add('location', self.request.build_absolute_uri(contest.get_absolute_url()))
            event.add('dtstart', contest.start_time.astimezone(dt_timezone.utc))
            event.add('dtend', contest.end_time.astimezone(dt_timezone.utc))
            event.add('dtstamp', now)
            cal.add_component(event)
        return cal.to_ical()

    def render_to_response(self, context, **kwargs):
        return HttpResponse(self.generate_ical(), content_type='text/calendar')


class ContestStats(TitleMixin, ContestMixin, DetailView):
    template_name = 'contest/stats.html'

    def get_title(self):
        return _('%s Statistics') % self.object.name

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        if not self.object.can_see_full_submission_list(self.request.user):
            raise Http404()

        queryset = Submission.objects.filter(contest_object=self.object, date__gt=self.object.start_time)

        ac_count = Count(Case(When(result='AC', then=Value(1)), output_field=IntegerField()))
        ac_rate = CombinedExpression(ac_count / Count('problem'), '*', Value(100.0), output_field=FloatField())

        status_count_queryset = list(
            queryset.values('problem__code', 'result').annotate(count=Count('result'))
                    .values_list('problem__code', 'result', 'count'),
        )
        labels, codes = [], []
        contest_problems = self.object.contest_problems.order_by('order').values_list('problem__name', 'problem__code')
        if contest_problems:
            labels, codes = zip(*contest_problems)
        num_problems = len(labels)
        status_counts = [[] for i in range(num_problems)]
        for problem_code, result, count in status_count_queryset:
            if problem_code in codes:
                status_counts[codes.index(problem_code)].append((result, count))

        result_data = defaultdict(partial(list, [0] * num_problems))
        for i in range(num_problems):
            for category in _get_result_data(defaultdict(int, status_counts[i]))['categories']:
                result_data[category['code']][i] = category['count']

        language_id_to_name = {id: name for id, name in Language.objects.values_list('id', 'name')}

        def id_to_name(data):
            return (language_id_to_name[data[0]], data[1])

        stats = {
            'problem_status_count': get_stacked_bar_chart(
                labels, result_data, settings.DMOJ_STATS_SUBMISSION_RESULT_COLORS,
            ),
            'problem_ac_rate': get_bar_chart(
                queryset.values('contest__problem__order', 'problem__name').annotate(ac_rate=ac_rate)
                        .order_by('contest__problem__order').values_list('problem__name', 'ac_rate'),
            ),
            'language_count': get_pie_chart(
                list(map(id_to_name, queryset.values('language_id').annotate(count=Count('language_id'))
                         .filter(count__gt=0).order_by('-count').values_list('language_id', 'count'))),
            ),
            'language_ac_rate': get_bar_chart(
                list(map(id_to_name, queryset.values('language_id').annotate(ac_rate=ac_rate)
                         .filter(ac_rate__gt=0).values_list('language_id', 'ac_rate'))),
            ),
        }

        context['stats'] = mark_safe(json.dumps(stats))

        return context

    def dispatch(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.can_edit:
            raise Http404()
        return super().dispatch(request, *args, **kwargs)


def _submission_count():
    # this is faster than Count('submission') due to JOIN + GROUP BY doesn't take
    # advantage of the index.
    return Coalesce(Subquery(
        ContestSubmission.objects.filter(participation=OuterRef('pk')).order_by()
        .values('participation').annotate(c=Count('id')).values('c'),
    ), 0)


def base_contest_ranking_queryset(contest):
    sort_fields = getattr(contest.format, 'ranking_sort_fields',
                          ('-score', 'cumtime', 'tiebreaker', '-submission_count'))
    return contest.users.filter(virtual__gt=ContestParticipation.SPECTATE) \
        .annotate(submission_count=_submission_count()) \
        .order_by('is_disqualified', *sort_fields)


def base_contest_frozen_ranking_queryset(contest):
    return contest.users.filter(virtual__gt=ContestParticipation.SPECTATE) \
        .annotate(submission_count=_submission_count()) \
        .order_by('is_disqualified', '-frozen_score', 'frozen_cumtime', 'frozen_tiebreaker', '-submission_count')


def _serialize_user(row, user_url_tpl, org_url_tpl, orgs):
    """Serialize the user/profile portion of a participation row into a JSON-safe dict."""
    username = row['user__user__username']
    display_name = row['user__username_display_override'] or username
    org_name, org_slug, org_logo = orgs.get(row['_org_id'], (None, None, None))
    badge_mini = row['_badge_mini']
    badge_name = row['_badge_name']

    return {
        'username': username,
        'display_name': display_name,
        'name': row['user__user__first_name'],
        'css_class': Profile.get_user_css_class(row['user__display_rank'], row['user__rating']),
        'url': user_url_tpl.replace('__USERNAME__', username),
        'organization': {
            'name': org_name,
            'url': org_url_tpl.replace('__SLUG__', org_slug),
            'logo': org_logo or None,
        } if org_name else None,
        'badge': {
            'mini': badge_mini,
            'name': badge_name,
        } if badge_mini else None,
    }


def _serialize_format_data(contest, problems, raw_format_data, frozen):
    """Transform raw format_data into an API-safe dict keyed by problem id."""
    result = {}
    for prob in problems:
        pid = str(prob.id)
        raw = (raw_format_data or {}).get(pid)
        if raw is not None:
            result[pid] = contest.format.get_format_data_for_api(raw, prob.points, frozen)
    return result


def make_contest_ranking_json(contest, problems, queryset, frozen=False):
    # Pre-compute URL templates once to avoid per-row reverse() overhead.
    _user_url_tpl = reverse('user_page', args=['__USERNAME__'])
    _org_url_tpl = reverse('organization_home', args=['__SLUG__'])

    # The user's first organisation (replicates Profile.organization). One subquery for the id,
    # then a single lookup of the distinct orgs.
    _org_qs = Organization.objects.filter(
        member=OuterRef('user'), is_unlisted=False,
    ).order_by('name', 'id')

    queryset = queryset.annotate(
        _org_id=Subquery(_org_qs.values('id')[:1]),
        _badge_mini=F('user__display_badge__mini'),
        _badge_name=F('user__display_badge__name'),
    ).values(
        'id', 'score', 'frozen_score', 'cumtime', 'frozen_cumtime',
        'tiebreaker', 'frozen_tiebreaker', 'is_disqualified', 'virtual',
        'format_data',
        'user_id', 'user__display_rank', 'user__rating',
        'user__username_display_override',
        'user__user__username', 'user__user__first_name',
        'rating__rating',
        '_org_id', '_badge_mini', '_badge_name',
    )

    rows = list(queryset)
    org_ids = {row['_org_id'] for row in rows} - {None}
    orgs = {pk: rest for pk, *rest in Organization.objects.filter(id__in=org_ids)
            .values_list('id', 'name', 'slug', 'logo_override_image')} if org_ids else {}

    participations_data = []
    for row in rows:
        participations_data.append({
            'id': row['id'],
            'score': float(row['frozen_score'] if frozen else row['score']),
            'cumtime': float(row['frozen_cumtime'] if frozen else row['cumtime']),
            'tiebreaker': float(row['frozen_tiebreaker'] if frozen else row['tiebreaker']),
            'is_disqualified': row['is_disqualified'],
            'virtual': row['virtual'],
            'rating': row['rating__rating'],
            'user': _serialize_user(row, _user_url_tpl, _org_url_tpl, orgs),
            'format_data': _serialize_format_data(contest, problems, row['format_data'], frozen),
        })
    return participations_data


def _add_ranks_to_participation_json(participations):
    rank = 0
    delta = 1
    last_key = None
    for p in participations:
        key = (p['is_disqualified'], p['score'], p['cumtime'], p['tiebreaker'])
        if key != last_key:
            rank += delta
            delta = 0
        delta += 1
        p['rank'] = rank
        last_key = key


def _hide_participation_result_json(participation):
    """Strip everything that could reveal results while they are hidden (e.g. VOI before unfreeze).
    Only which problems were attempted is kept, so the client can render a '?' cell for them."""
    participation['score'] = participation['cumtime'] = participation['tiebreaker'] = None
    participation['format_data'] = {pid: {'hidden': True} for pid in (participation['format_data'] or {})}


class ContestRankingBase(ContestMixin, TitleMixin, DetailView):
    template_name = 'contest/ranking.html'
    tab = None

    def get_title(self):
        raise NotImplementedError()

    def get_content_title(self):
        return self.object.name

    @property
    def is_frozen(self):
        return False

    def check_can_see_own_scoreboard(self):
        if not self.object.can_see_own_scoreboard(self.request.user):
            raise Http404()

    def _build_json_base(self):
        """Returns (problems, problems_data, contest_dict) with fields shared by all ranking JSON views."""
        contest = self.object
        problems = list(
            contest.contest_problems.select_related('problem').defer('problem__description').order_by('order'),
        )
        problems_data = [
            {
                'id': prob.id,
                'code': prob.problem.code,
                'label': contest.get_label_for_problem(i),
                'name': prob.problem.name,
                'points': float(prob.points),
                'is_pretested': prob.is_pretested,
                'url': reverse('problem_detail', args=[prob.problem.code]),
            }
            for i, prob in enumerate(problems)
        ]
        contest_data = {
            'key': contest.key,
            'format': contest.format_name,
            'format_config': contest.format.config,
            'can_edit': self.can_edit,
            **({
                'admin_url_template': reverse(
                    'admin:judge_contestparticipation_change',
                    args=[0],
                ).replace('/0/', '/__ID__/'),
                'can_change_participation': self.request.user.has_perm(
                    'judge.change_contestparticipation',
                ),
                'disqualify_url': reverse('contest_participation_disqualify', args=[contest.key]),
            } if self.can_edit else {}),
            'points_precision': contest.points_precision,
            'run_pretests_only': contest.run_pretests_only,
            'ended': contest.ended,
            'url_templates': {
                'all_submissions': reverse('contest_all_user_submissions', args=[contest.key, '__USERNAME__']),
                'problem_submissions': reverse(
                    'contest_user_submissions',
                    args=[contest.key, '__USERNAME__', '__PROBLEM__'],
                ),
            },
            'rating_config': {
                'values': RATING_VALUES,
                'classes': RATING_CLASS,
                'names': RATING_LEVELS,
            },
        }
        return problems, problems_data, contest_data

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        self.check_can_see_own_scoreboard()
        context['tab'] = self.tab
        result_hidden = self.object.should_hide_result(self.request.user, self.request.participation)
        context['result_hidden'] = result_hidden
        context['result_globally_hidden'] = result_hidden and self.object._now < self.object.get_unfreeze_time()
        return context


class ContestRanking(ContestRankingBase):
    tab = 'ranking'
    show_virtual = False

    def get_title(self):
        return _('%s Rankings') % self.object.name

    @cached_property
    def is_frozen(self):
        return self.object.is_frozen and not self.can_edit

    @cached_property
    def _virtual_participation(self):
        p = self.request.participation
        if (p is not None and
                p.contest_id == self.object.id and
                p.virtual > ContestParticipation.LIVE and
                self.object.can_replay):
            return p
        return None

    @property
    def bypass_cache_ranking(self):
        return (
            self.object.scoreboard_cache_timeout == 0 or
            self.can_edit or
            (self.request.user.is_authenticated and not self.object.can_see_full_scoreboard(self.request.user))
        )

    @cached_property
    def can_show_virtual(self):
        contest = self.object
        return contest.ended and not contest.disallow_virtual

    def _resolve_show_virtual(self):
        if not self.can_show_virtual:
            self.show_virtual = False
        elif 'show_virtual' in self.request.GET:
            self.show_virtual = self.request.session['show_virtual'] = \
                self.request.GET.get('show_virtual').lower() == 'true'
        else:
            self.show_virtual = self.request.session.get('show_virtual', False)

    def get_ranking_queryset(self):
        if self.is_frozen:
            queryset = base_contest_frozen_ranking_queryset(self.object)
        else:
            queryset = base_contest_ranking_queryset(self.object)
        if not self.show_virtual:
            queryset = queryset.filter(virtual=ContestParticipation.LIVE)
        return queryset

    @property
    def _show_full_ranking(self):
        return self.object.can_see_full_scoreboard(self.request.user)

    @cached_property
    def _result_hidden(self):
        return self.object.should_hide_result(self.request.user, self.request.participation)

    @property
    def json_cache_key(self):
        return f'contest_ranking_json_{self.object.key}_{self.show_virtual}_{self.is_frozen}_' \
               f'{self._result_hidden}_{self.request.LANGUAGE_CODE}'

    def _build_ranking_json_data(self):
        contest = self.object
        problems, problems_data, contest_data = self._build_json_base()

        result_hidden = self._result_hidden
        if not self._show_full_ranking:
            queryset = contest.users.filter(user=self.request.profile, virtual=ContestParticipation.LIVE)
            participations = make_contest_ranking_json(contest, problems, queryset)
            for p in participations:
                p['rank'] = '???'
        else:
            queryset = self.get_ranking_queryset()
            if result_hidden:
                # Order by name (not score) so the row order doesn't leak the standings.
                queryset = queryset.order_by('is_disqualified', 'user__user__username')
            participations = make_contest_ranking_json(contest, problems, queryset, frozen=self.is_frozen)
            if result_hidden:
                for p in participations:
                    p['rank'] = '?'
            else:
                _add_ranks_to_participation_json(participations)

        if result_hidden:
            for p in participations:
                _hide_participation_result_json(p)

        contest_data['result_hidden'] = result_hidden
        contest_data['is_frozen'] = self.is_frozen
        contest_data['has_rating'] = contest.ratings.exists()

        return {'contest': contest_data, 'problems': problems_data, 'participations': participations}

    def _build_virtual_json_data(self):
        virtual_part = self._virtual_participation
        contest = self.object
        problems, problems_data, contest_data = self._build_json_base()
        contest_data['is_frozen'] = self.is_frozen
        contest_data['has_rating'] = contest.ratings.exists()

        own_subs = []
        for prob_id, points, result, sub_date in (
            ContestSubmission.objects
            .filter(participation=virtual_part)
            .values_list('problem_id', 'points', 'submission__result', 'submission__date')
            .order_by('submission__date')
        ):
            if result in (None, 'CE', 'IE'):
                continue
            t = (sub_date - virtual_part.real_start).total_seconds()
            own_subs.append([prob_id, float(points), round(t, 3)])

        profile = self.request.profile
        _user_url_tpl = reverse('user_page', args=['__USERNAME__'])
        username = profile.user.username
        return {
            'contest': contest_data,
            'problems': problems_data,
            'own': {
                'id': virtual_part.id,
                'real_start': int(virtual_part.real_start.timestamp()),
                'is_disqualified': virtual_part.is_disqualified,
                'virtual': virtual_part.virtual,
                'rating': profile.rating,
                'user': {
                    'username': username,
                    'display_name': profile.username_display_override or username,
                    'name': profile.user.first_name,
                    'css_class': profile.css_class,
                    'url': _user_url_tpl.replace('__USERNAME__', username),
                    'organization': None,
                    'badge': None,
                },
                'subs': own_subs,
            },
        }

    def get_cached_json_ranking_data(self):
        if self._virtual_participation:
            return self._build_virtual_json_data()
        if self.bypass_cache_ranking:
            return self._build_ranking_json_data()
        cached = cache.get(self.json_cache_key)
        if cached is None:
            start = time_module.monotonic()
            cached = self._build_ranking_json_data()
            cache.set(self.json_cache_key, cached, self.object.scoreboard_cache_timeout)
            logger.info('contest ranking rebuilt', contest_key=self.object.key,
                        participant_count=len(cached['participations']), show_virtual=self.show_virtual,
                        is_frozen=self.is_frozen, duration_ms=round((time_module.monotonic() - start) * 1000, 1))
        return cached

    def _inject_replay_url(self, data):
        contest = self.object
        if not contest.can_replay or 'contest' not in data:
            return data
        return {
            **data,
            'contest': {
                **data['contest'],
                'replay_url': reverse('contest_replay_data', args=[contest.key, contest.replay_version]),
                'replay_duration': int((contest.end_time - contest.start_time).total_seconds()),
                'supports_frozen': contest.format.supports_frozen,
            },
        }

    def get(self, request, *args, **kwargs):
        if 'data' in request.GET:
            self.object = self.get_object()
            self._resolve_show_virtual()
            self.check_can_see_own_scoreboard()
            return JsonResponse(self._inject_replay_url(self.get_cached_json_ranking_data()))
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        self._resolve_show_virtual()
        context = super().get_context_data(**kwargs)
        context['has_rating'] = self.object.ratings.exists()
        context['show_virtual'] = self.show_virtual
        context['can_show_virtual'] = self.can_show_virtual
        context['has_ghosts'] = self.object.csv_ranking == Contest.HAS_GHOST_PARTICIPATION and self.object.can_replay
        context['is_frozen'] = self.is_frozen
        context['cache_timeout'] = 0 if self.bypass_cache_ranking else self.object.scoreboard_cache_timeout
        context['can_see_full_submission_list'] = self.object.can_see_full_submission_list(self.request.user)
        ranking_json = json.dumps(self._inject_replay_url(self.get_cached_json_ranking_data()))
        # Same as ranking_json.translate(_json_script_escapes), but much much faster
        for char, escaped in _json_script_escapes.items():
            ranking_json = ranking_json.replace(chr(char), escaped)
        context['ranking_json'] = ranking_json
        return context


class ContestPublicRanking(ContestRanking):
    def check_can_see_own_scoreboard(self):
        # ignore this check, we want to show the scoreboard to everyone
        pass

    @property
    def _show_full_ranking(self):
        return True

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        ranking_access_code = self.object.ranking_access_code
        if not ranking_access_code or ranking_access_code != request.GET.get('code'):
            logger.warning('contest public ranking denied', contest_key=self.object.key, user_id=request.user.id,
                           reason='no_access_code' if not ranking_access_code else 'wrong_access_code')
            return generic_message(request, _('Ranking access code required'),
                                   _('You need to provide a valid ranking access code to access this page.'))

        return super().get(request, *args, **kwargs)


class ContestOfficialRanking(ContestRankingBase):
    template_name = 'contest/official-ranking.html'
    ranking_table_template = get_template('contest/official-ranking-table.html')
    tab = 'official_ranking'

    def get_title(self):
        return _('%s Official Rankings') % self.object.name

    def get_rendered_ranking_table(self):
        users, problems, total_ac = self.get_ranking_list()
        return self.ranking_table_template.render(request=self.request, context={
            'table_id': 'ranking-table',
            'users': users,
            'problems': problems,
            'total_ac': total_ac,
            'contest': self.object,
            'has_rating': self.object.ratings.exists(),
            'is_frozen': self.is_frozen,
            'perms': PermWrapper(self.request.user),
            'can_edit': self.can_edit,
            'is_ICPC_format': (self.object.format.name == ICPCContestFormat.name),
        })

    def get_ranking_list(self):
        def display_points(points):
            return format_html(
                '<td class="user-points">{points}</td>',
                points=floatformat(points),
            )

        users, problems = parse_csv_ranking(self.object.csv_ranking)

        for user in users:
            user['result_cell'] = display_points(user['total_score'])
            user['problem_cells'] = [display_points(points) for points in user['scores']]

        users = list(zip(range(1, len(users) + 1), users))

        return users, problems, {}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['rendered_ranking_table'] = self.get_rendered_ranking_table()
        context['has_rating'] = False
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        # HAS_GHOST_PARTICIPATION is a sentinel for the ghost-participations toggle, not real CSV data.
        if not self.object.csv_ranking or self.object.csv_ranking == Contest.HAS_GHOST_PARTICIPATION:
            raise Http404()

        # If the csv_ranking is an url, redirect to it
        # (the check is not perfect, but it's good enough)
        if self.object.csv_ranking.startswith('http'):
            return redirect(self.object.csv_ranking)

        return super().get(request, *args, **kwargs)


class ContestBalloons(ContestMixin, TitleMixin, DetailView):
    template_name = 'contest/balloons.html'

    def get_title(self):
        return self.object.name

    def get_accepted_submissions(self):
        queryset = Submission.objects.all()
        use_straight_join(queryset)
        queryset = queryset.filter(contest_object=self.object, result='AC', date__lt=self.object.frozen_time)
        queryset = submission_related(queryset).order_by('judged_date')

        # We only consider the first AC submission of each team in each problem
        # I don't really want to right a raw SQL query to do that so i do it here instead
        accepted_problems = set()
        submissions = []

        for submission in queryset:
            key = (submission.user.user.username, submission.problem.id)
            if key in accepted_problems:
                continue
            submissions.append(submission)
            accepted_problems.add(key)

        return submissions

    def get_context_data(self, **kwargs):
        context = super(ContestBalloons, self).get_context_data(**kwargs)
        context['balloons_done'] = max(0, int(self.request.GET.get('balloons_done', 0)) - 1)
        context['accept_submissions'] = self.get_accepted_submissions()[context['balloons_done']:]
        context['color_map'] = settings.VNOJ_BALLOON_COLORS
        return context

    def dispatch(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.can_edit or request.user.has_perm('judge.view_contest_balloons'):
            return super().dispatch(request, *args, **kwargs)
        else:
            logger.warning('contest balloons access denied', contest_key=self.object.key, user_id=request.user.id)
            return HttpResponseForbidden()


class ContestParticipationDisqualify(ContestMixin, SingleObjectMixin, View):
    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not contest.is_editable_by(self.request.user):
            logger.warning('contest disqualify denied', contest_key=contest.key, user_id=self.request.user.id)
            raise Http404()
        return contest

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        try:
            participation = self.object.users.get(pk=request.POST.get('participation'))
        except ObjectDoesNotExist:
            logger.warning('contest disqualify participation not found', contest_key=self.object.key,
                           user_id=request.user.id, participation_id=request.POST.get('participation'))
        else:
            logger.info('contest disqualify toggled', contest_key=self.object.key, user_id=request.user.id,
                        participation_id=participation.id, disqualified=not participation.is_disqualified)
            participation.set_disqualified(not participation.is_disqualified)
        return HttpResponseRedirect(reverse('contest_ranking', args=(self.object.key,)))


def contest_replay_data_path(contest):
    replay_dir = os.path.join(settings.MEDIA_ROOT, settings.CONTEST_REPLAY_MEDIA_DIR)
    filename = f'{contest.key}_v{contest.replay_version}.json'
    return os.path.join(replay_dir, filename), filename


def build_contest_replay_data(contest):
    duration = int((contest.end_time - contest.start_time).total_seconds())

    problems = list(
        contest.contest_problems
        .select_related('problem').defer('problem__description').order_by('order'),
    )

    parts_qs = contest.users.filter(virtual=ContestParticipation.LIVE)
    participations_data = make_contest_ranking_json(contest, problems, parts_qs)
    for p in participations_data:
        del p['score'], p['cumtime'], p['tiebreaker'], p['format_data']

    subs_qs = (
        ContestSubmission.objects
        .filter(
            participation__contest=contest,
            participation__virtual=ContestParticipation.LIVE,
        )
        .values_list('participation_id', 'problem_id', 'points', 'submission__result', 'submission__date')
        .order_by('submission__date')
    )

    subs = []
    for part_id, prob_id, points, result, sub_date in subs_qs:
        if result in (None, 'CE', 'IE'):
            continue
        t = (sub_date - contest.start_time).total_seconds()
        subs.append([part_id, prob_id, float(points), round(t, 3)])

    return {
        'start': int(contest.start_time.timestamp()),
        'duration': duration,
        'frozen': 0,
        'problems': [prob.id for prob in problems],
        'participations': participations_data,
        'subs': subs,
    }


def write_contest_replay_data(contest, data):
    filepath, filename = contest_replay_data_path(contest)
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    tmp = filepath + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, separators=(',', ':'))
    os.replace(tmp, filepath)
    return filepath, filename


class ContestReplayData(ContestMixin, SingleObjectMixin, View):
    def get(self, request, *args, **kwargs):
        contest = self.get_object()

        if not contest.can_replay:
            logger.info('contest replay rejected', contest_key=contest.key, reason='not_replayable')
            raise Http404()

        version = kwargs['version']
        if version != contest.replay_version:
            logger.info('contest replay rejected', contest_key=contest.key, reason='stale_version',
                        requested_version=version, replay_version=contest.replay_version)
            raise Http404()

        filepath, filename = self.prepare_replay_data(contest)

        if getattr(settings, 'DMOJ_CONTEST_REPLAY_INTERNAL', None):
            url_path = '%s/%s' % (settings.DMOJ_CONTEST_REPLAY_INTERNAL, filename)
        else:
            url_path = None

        response = HttpResponse(content_type='application/json')
        response['Cache-Control'] = 'public, max-age=31536000, immutable'
        add_file_response(request, response, url_path, filepath)
        return response

    def prepare_replay_data(self, contest):
        filepath, filename = contest_replay_data_path(contest)
        if not os.path.exists(filepath):
            start = time_module.monotonic()
            data = build_contest_replay_data(contest)
            write_contest_replay_data(contest, data)
            logger.info('contest replay data built', contest_key=contest.key, replay_version=contest.replay_version,
                        participant_count=len(data['participations']), submission_count=len(data['subs']),
                        duration_ms=round((time_module.monotonic() - start) * 1000, 1))
        return filepath, filename


class ContestMossMixin(ContestMixin, PermissionRequiredMixin):
    permission_required = 'judge.moss_contest'
    permission_denied_message = _('You are not allowed to run MOSS.')

    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if settings.MOSS_API_KEY is None or not contest.is_editable_by(self.request.user):
            logger.warning('contest moss denied', contest_key=contest.key, user_id=self.request.user.id,
                           reason='moss_not_configured' if settings.MOSS_API_KEY is None else 'not_editable')
            raise Http404()
        return contest


class ContestMossView(ContestMossMixin, TitleMixin, DetailView):
    template_name = 'contest/moss.html'

    def get_title(self):
        return _('%s MOSS Results') % self.object.name

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        problems = list(map(attrgetter('problem'), self.object.contest_problems.order_by('order')
                                                              .select_related('problem')))
        languages = list(map(itemgetter(0), ContestMoss.LANG_MAPPING))

        results = ContestMoss.objects.filter(contest=self.object)
        moss_results = defaultdict(list)
        for result in results:
            moss_results[result.problem].append(result)

        for result_list in moss_results.values():
            result_list.sort(key=lambda x: languages.index(x.language))

        context['languages'] = languages
        context['has_results'] = results.exists()
        context['moss_results'] = [(problem, moss_results[problem]) for problem in problems]

        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        status = run_moss.delay(self.object.key)
        logger.info('contest moss scheduled', contest_key=self.object.key, user_id=request.user.id, task_id=status.id)
        return redirect_to_task_status(
            status, message=_('Running MOSS for %s...') % (self.object.name,),
            redirect=reverse('contest_moss', args=(self.object.key,)),
        )


class ContestMossDelete(ContestMossMixin, SingleObjectMixin, View):
    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        deleted_count, _deleted = ContestMoss.objects.filter(contest=self.object).delete()
        logger.info('contest moss results deleted', contest_key=self.object.key, user_id=request.user.id,
                    deleted_count=deleted_count)
        return HttpResponseRedirect(reverse('contest_moss', args=(self.object.key,)))


class ContestTagDetailAjax(DetailView):
    model = ContestTag
    context_object_name = 'tag'
    template_name = 'contest/tag-ajax.html'


class ContestTagDetail(TitleMixin, ContestTagDetailAjax):
    template_name = 'contest/tag.html'

    def get_title(self):
        return _('Contest tag: %s') % self.object.name


class CreateContest(PermissionRequiredMixin, TitleMixin, CreateView):
    template_name = 'contest/create.html'
    model = Contest
    form_class = ContestForm
    permission_required = 'judge.add_contest'
    permission_denied_message = _('You are not allowed to create contests.')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_title(self):
        return _('Create new contest')

    def get_content_title(self):
        return _('Create new contest')

    def get_contest_problem_formset(self):
        if self.request.POST:
            return ProposeContestProblemFormSet(self.request.POST, form_kwargs={'user': self.request.user})
        return ProposeContestProblemFormSet(form_kwargs={'user': self.request.user})

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)
        data['contest_problem_formset'] = self.get_contest_problem_formset()
        return data

    def save_contest_form(self, form):
        self.object = form.save()
        self.object.authors.add(self.request.profile)
        self.object.save()

    def post(self, request, *args, **kwargs):
        self.object = None
        form = self.get_form()
        form_set = self.get_contest_problem_formset()
        if form.is_valid() and form_set.is_valid():
            if settings.VNOJ_OFFICIAL_CONTEST_MODE:
                form.instance.push_announcements = True
                form.instance.disallow_virtual = True
            with revisions.create_revision(atomic=True):
                self.save_contest_form(form)
                problems = form_set.save(commit=False)
                for problem in problems:
                    problem.contest = self.object
                    problem.save()

                revisions.set_comment(_('Created on site'))
                revisions.set_user(self.request.user)
            on_new_contest.delay(self.object.key)
            logger.info('contest created', contest_key=self.object.key, contest_id=self.object.id,
                        user_id=request.user.id, problem_count=len(problems),
                        organization_id=self.object.organization_id)
            return HttpResponseRedirect(self.get_success_url())
        else:
            logger.warning('contest create validation failed', user_id=request.user.id,
                           error_fields=sorted(form.errors.keys()),
                           problem_error_count=sum(1 for errors in form_set.errors if errors))
            return self.render_to_response(self.get_context_data(*args, **kwargs))

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except PermissionDenied as e:
            logger.warning('contest create denied', user_id=request.user.id, reason=str(e))
            return generic_message(request, _('Permission denied'), e)


class EditContest(ContestMixin, LoginRequiredMixin, TitleMixin, UpdateView):
    template_name = 'contest/edit.html'
    model = Contest
    form_class = ContestForm

    def get_object(self, queryset=None):
        contest = super(EditContest, self).get_object(queryset)
        if not contest.is_editable_by(self.request.user):
            raise PermissionDenied(_('You are not allowed to edit this contest.'))
        return contest

    def get_form_kwargs(self):
        kwargs = super(EditContest, self).get_form_kwargs()
        if self.object.organization:
            kwargs['org_pk'] = self.object.organization.id

        kwargs['user'] = self.request.user
        return kwargs

    def get_title(self):
        return _('Editing contest {0}').format(self.object.name)

    def get_content_title(self):
        return mark_safe(escape(_('Editing contest %s')) % (
            format_html('<a href="{1}">{0}</a>', self.object.name,
                        reverse('contest_view', args=[self.object.key]))))

    def get_contest_problem_formset(self):
        if self.request.POST:
            return ProposeContestProblemFormSet(self.request.POST, instance=self.get_object(),
                                                form_kwargs={'user': self.request.user})
        return ProposeContestProblemFormSet(instance=self.get_object(), form_kwargs={'user': self.request.user})

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)
        data['contest_problem_formset'] = self.get_contest_problem_formset()
        data['contest_org'] = self.object.organization
        data['cross_org_problem_selection'] = settings.CROSS_ORGANIZATION_PROBLEM_SELECTION
        return data

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        form_set = self.get_contest_problem_formset()

        if form.is_valid() and form_set.is_valid():
            with revisions.create_revision(atomic=True):
                form.save()
                problems = form_set.save(commit=False)

                for problem in form_set.deleted_objects:
                    problem.delete()

                for problem in problems:
                    problem.contest = self.object
                    problem.save()

                revisions.set_comment(_('Edited from site'))
                revisions.set_user(self.request.user)

                rescore_queued = any(f in form.changed_data for f in ('frozen_last_minutes', 'format_name'))
                if rescore_queued:
                    transaction.on_commit(rescore_contest.s(self.object.key).delay)

            logger.info('contest updated', contest_key=self.object.key, user_id=request.user.id,
                        changed_fields=form.changed_data, changed_problem_count=len(problems),
                        deleted_problem_count=len(form_set.deleted_objects), rescore_queued=rescore_queued)
            return HttpResponseRedirect(self.get_success_url())
        else:
            logger.warning('contest edit validation failed', contest_key=self.object.key, user_id=request.user.id,
                           error_fields=sorted(form.errors.keys()),
                           problem_error_count=sum(1 for errors in form_set.errors if errors))
            return self.render_to_response(self.get_context_data(object=self.object))


class ContestDelete(LoginRequiredMixin, ContestMixin, SingleObjectMixin, View):
    def post(self, request, *args, **kwargs):
        contest = self.get_object()
        if not contest.is_editable_by(request.user):
            raise PermissionDenied(_('You are not allowed to delete this contest.'))
        if contest.ratings.exists():
            raise PermissionDenied(_('Rated contests cannot be deleted.'))
        contest_key, contest_id = contest.key, contest.id
        contest.delete()
        logger.info('contest deleted', contest_key=contest_key, contest_id=contest_id, user_id=request.user.id)
        return HttpResponseRedirect(reverse('contest_list'))


class ContestDataMixin(ContestMixin, LoginRequiredMixin):
    @cached_property
    def data_path(self):
        return os.path.join(settings.DMOJ_CONTEST_DATA_CACHE, '%s.zip' % self.object.id)

    def get_object(self, queryset=None):
        if not settings.DMOJ_CONTEST_DATA_DOWNLOAD:
            raise Http404()
        contest = super().get_object(queryset)
        if not contest.is_editable_by(self.request.user):
            raise PermissionDenied(_('You are not allowed to edit this contest.'))
        if not contest.ended:
            raise PermissionDenied(_('Please wait until the contest has ended to download data.'))
        return contest


class ContestPrepareData(ContestDataMixin, TitleMixin, SingleObjectMixin, FormView):
    title = gettext_lazy('Download contest data')
    template_name = 'contest/prepare-data.html'
    form_class = ContestDownloadDataForm

    @cached_property
    def _now(self):
        return timezone.now()

    @cached_property
    def can_prepare_data(self):
        return (
            self.object.data_last_downloaded is None or
            self.object.data_last_downloaded + settings.DMOJ_CONTEST_DATA_DOWNLOAD_RATELIMIT < self._now or
            not os.path.exists(self.data_path)
        )

    @cached_property
    def data_cache_key(self):
        return 'celery_status_id:contest_data_download_%s' % self.object.id

    @cached_property
    def in_progress_url(self):
        status_id = cache.get(self.data_cache_key)
        status = task_status_by_id(status_id).status if status_id else None
        return (
            self.build_task_url(status_id)
            if status in ('PENDING', 'PROGRESS', 'STARTED')
            else None
        )

    def build_task_url(self, status_id):
        return task_status_url_by_id(
            status_id,
            message=_('Preparing data for %s...') % (self.object.name,),
            redirect=reverse('contest_prepare_data', args=(self.object.key,)),
        )

    def form_valid(self, form):
        self.object.data_last_downloaded = self._now
        self.object.save()
        status = prepare_contest_data.delay(self.object.id, json.dumps(form.cleaned_data))
        cache.set(self.data_cache_key, status.id)
        logger.info('contest data preparation scheduled', contest_key=self.object.key, user_id=self.request.user.id,
                    task_id=status.id)
        return HttpResponseRedirect(self.build_task_url(status.id))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['can_prepare_data'] = self.can_prepare_data
        context['can_download_data'] = os.path.exists(self.data_path)
        context['in_progress_url'] = self.in_progress_url
        context['ratelimit'] = settings.DMOJ_CONTEST_DATA_DOWNLOAD_RATELIMIT

        if not self.can_prepare_data:
            context['time_until_can_prepare'] = (
                settings.DMOJ_CONTEST_DATA_DOWNLOAD_RATELIMIT - (self._now - self.object.data_last_downloaded)
            )
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.can_prepare_data or self.in_progress_url is not None:
            logger.warning('contest data preparation rejected', contest_key=self.object.key, user_id=request.user.id,
                           reason='rate_limited' if not self.can_prepare_data else 'in_progress')
            raise PermissionDenied('You are not allowed to prepare new data.')
        return super().post(request, *args, **kwargs)


class ContestDownloadData(ContestDataMixin, SingleObjectMixin, View):
    def get(self, request, *args, **kwargs):
        self.object = self.get_object()

        if not os.path.exists(self.data_path):
            logger.info('contest data download rejected', contest_key=self.object.key, user_id=request.user.id,
                        reason='not_prepared')
            raise Http404()

        logger.info('contest data downloaded', contest_key=self.object.key, user_id=request.user.id)
        response = HttpResponse()

        if hasattr(settings, 'DMOJ_CONTEST_DATA_INTERNAL'):
            url_path = '%s/%s.zip' % (settings.DMOJ_CONTEST_DATA_INTERNAL, self.object.id)
        else:
            url_path = None
        add_file_response(request, response, url_path, self.data_path)

        response['Content-Type'] = 'application/zip'
        response['Content-Disposition'] = 'attachment; filename=%s-data.zip' % self.object.key
        return response


class ContestProblemMakePublic(LoginRequiredMixin, ContestMixin, SingleObjectMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if request.method != 'POST':
            return HttpResponseForbidden()

        return super(ContestProblemMakePublic, self).dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        contest = self.get_object()

        if not contest.is_editable_by(request.user):
            raise PermissionDenied(_('You do not have permission to edit this contest.'))

        now = timezone.now()
        made_public = 0
        contest_problems = contest.contest_problems.prefetch_related('problem').all()
        for contest_problem in contest_problems:
            problem = contest_problem.problem
            # - users only require write permissions for **private** problems.
            # This is not a bug! As many users include
            # public problems in their contests, this allows them to make
            # other problems public without needing write permissions for everything.
            is_editable = problem.is_editable_by(request.user)

            if not problem.is_public:
                if not is_editable:
                    raise PermissionDenied(_('You do not have permission to edit this problem.'))
                problem.is_public = True
                problem.date = timezone.localtime(contest.end_time) + timedelta(seconds=contest_problem.order)
                problem.save(update_fields=['is_public', 'date'])
                rescore_problem.delay(problem.id)
                made_public += 1
                logger.debug('contest problem made public', contest_key=contest.key, problem_code=problem.code)

            if is_editable:
                Solution.objects.filter(problem=problem, is_public=False).update(is_public=True, publish_on=now)

        logger.info('contest problems made public', contest_key=contest.key, user_id=request.user.id,
                    problem_count=made_public)
        return HttpResponseRedirect(reverse('contest_view', args=(contest.key,)))


class ContestProblemSetSource(LoginRequiredMixin, ContestMixin, SingleObjectMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if request.method != 'POST':
            return HttpResponseForbidden()

        return super(ContestProblemSetSource, self).dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied()

        contest = self.get_object()
        updated = Problem.objects.filter(contests__contest=contest, source='').update(source='c:%s' % contest.key)
        logger.info('contest problem source set', contest_key=contest.key, user_id=request.user.id,
                    problem_count=updated)
        return HttpResponseRedirect(reverse('contest_view', args=(contest.key,)))
