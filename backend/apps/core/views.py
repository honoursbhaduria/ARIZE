from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from datetime import timedelta

import httpx

from django.db import IntegrityError, connection
from django.db.models import Avg, Count, Q, Sum
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from .models import (
    UserProfile,
    WorkoutSession,
    NutritionLog,
    SleepLog,
    FitnessBandSync,
    RAGMemoryEntry,
    RecommendationLog,
    WhatsAppLog,
    ShoppingSuggestion,
    MusicRecommendation,
    ProgressPhoto,
    NotificationPreference,
    Cart,
    CartItem,
)
from .thumbnails import make_thumbnail
from .serializers import (
    ProgressPhotoListSerializer,
    SignupSerializer,
    UserProfileSerializer,
    ChatSerializer,
    FoodSearchSerializer,
    WorkoutSessionSerializer,
    CVAnalyzeSerializer,
    VideoWorkoutAnalyzeSerializer,
    NutritionLogSerializer,
    FoodImageSerializer,
    SleepLogSerializer,
    FitnessBandSyncSerializer,
    RAGMemorySerializer,
    RecommendationRequestSerializer,
    HeartHealthPredictionSerializer,
    WhatsAppSerializer,
    ShoppingSerializer,
    MusicSerializer,
    ProgressPhotoSerializer,
    NotificationPreferenceSerializer,
    CartSerializer,
    AddToCartSerializer,
)
from .services import (
    build_rag_response,
    nutrition_lookup,
    workout_recommendation,
    predict_heart_health,
    generate_ai_workout_plan,
    ai_workout_recommendation,
    gymnasium_workout_analysis,
    ai_workout_analysis,
    consistency_feedback,
    shopping_suggestions,
    pseudo_embedding,
    fastapi_post,
    calculate_streak,
    recognize_food_from_image,
    search_wikipedia_products,
    audius_mood_tracks,
    audius_search_tracks,
    AUDIUS_MOOD_TITLES,
    parse_food_query,
    with_portion,
    generate_shopping_links,
    ai_shopping_chat,
    groq_calorie_lookup,
    retrieve_chat_memory_context,
)


def get_effective_user(request):
    """Return authenticated user or None for guest requests."""
    if request.user and request.user.is_authenticated:
        return request.user
    return None


class HealthView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        payload = {'status': 'ok', 'service': 'beasttrack-api'}
        if request.query_params.get('db') in ('1', 'true', 'yes'):
            try:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT 1')
                    cursor.fetchone()
                payload['database'] = 'ok'
            except Exception:
                return Response(
                    {'status': 'error', 'service': 'beasttrack-api', 'database': 'unavailable'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        return Response(payload)


class SignupView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = SignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            user = serializer.save()
        except IntegrityError:
            # Another request registered the same username/email a moment earlier.
            return Response({'detail': 'A user with that username or email already exists.'}, status=status.HTTP_400_BAD_REQUEST)
        ensure_user_records(user)
        refresh = RefreshToken.for_user(user)
        return Response(
            {
                'user': {'id': user.id, 'username': user.username, 'email': user.email},
                'tokens': {'access': str(refresh.access_token), 'refresh': str(refresh)},
            },
            status=status.HTTP_201_CREATED,
        )


class LoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        username = (request.data.get('username') or '').strip()
        password = request.data.get('password')

        if not username or not password:
            return Response({'detail': 'Username/email and password are required.'}, status=status.HTTP_400_BAD_REQUEST)

        # Match either username or email (case-insensitive)
        candidates = list(
            User.objects.filter(
                Q(username__iexact=username) | Q(email__iexact=username)
            )
        )

        user = None
        for candidate in candidates:
            if candidate.check_password(password):
                user = candidate
                break

        if not user:
            return Response({'detail': 'Invalid username/email or password.'}, status=status.HTTP_401_UNAUTHORIZED)

        if not user.is_active:
            return Response({'detail': 'This account is inactive.'}, status=status.HTTP_403_FORBIDDEN)

        ensure_user_records(user)

        refresh = RefreshToken.for_user(user)
        return Response(
            {
                'user': {'id': user.id, 'username': user.username, 'email': user.email},
                'tokens': {'access': str(refresh.access_token), 'refresh': str(refresh)},
            }
        )


def get_or_create_safely(model, defaults=None, **lookup):
    """get_or_create that survives two requests creating the same row at once."""
    try:
        return model.objects.get_or_create(defaults=defaults, **lookup)
    except IntegrityError:
        return model.objects.get(**lookup), False


def ensure_user_records(user):
    get_or_create_safely(UserProfile, user=user)
    get_or_create_safely(NotificationPreference, user=user)


def get_or_create_user_by_email(email, preferred_username=''):
    user = User.objects.filter(email__iexact=email).first()
    if user:
        return user

    base_username = (preferred_username or email.split('@')[0] or 'user').strip()
    candidate_username = base_username
    counter = 1
    while User.objects.filter(username__iexact=candidate_username).exists():
        candidate_username = f"{base_username}_{counter}"
        counter += 1

    user = User.objects.create_user(username=candidate_username, email=email)
    user.set_unusable_password()
    user.save()
    return user


class SupabaseLoginView(APIView):
    """Exchange a verified Supabase session for this API's JWT pair."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        access_token = (request.data.get('access_token') or '').strip()
        if not access_token:
            return Response({'detail': 'Supabase access token is required.'}, status=status.HTTP_400_BAD_REQUEST)

        if not settings.SUPABASE_URL or not settings.SUPABASE_ANON_KEY:
            return Response({'detail': 'Supabase sign-in is not configured on the server.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        try:
            sb_response = httpx.get(
                f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/user",
                headers={'apikey': settings.SUPABASE_ANON_KEY, 'Authorization': f'Bearer {access_token}'},
                timeout=10,
            )
        except httpx.HTTPError:
            return Response({'detail': 'Unable to reach the authentication provider.'}, status=status.HTTP_502_BAD_GATEWAY)

        if sb_response.status_code != 200:
            return Response({'detail': 'Your session is invalid or has expired. Please sign in again.'}, status=status.HTTP_401_UNAUTHORIZED)

        sb_user = sb_response.json()
        email = (sb_user.get('email') or '').strip().lower()
        if not email:
            return Response({'detail': 'Your account has no email address.'}, status=status.HTTP_400_BAD_REQUEST)

        metadata = sb_user.get('user_metadata') or {}
        user = get_or_create_user_by_email(email, metadata.get('username', ''))
        if not user.is_active:
            return Response({'detail': 'This account is inactive.'}, status=status.HTTP_403_FORBIDDEN)

        ensure_user_records(user)

        refresh = RefreshToken.for_user(user)
        return Response(
            {
                'user': {'id': user.id, 'username': user.username, 'email': user.email},
                'tokens': {'access': str(refresh.access_token), 'refresh': str(refresh)},
            }
        )


class DemoLoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        demo_username = 'demo_user'
        demo_email = 'demo@arize.ai'

        user = User.objects.filter(username=demo_username).first() or User.objects.filter(email=demo_email).first()
        if not user:
            user, _ = get_or_create_safely(User, username=demo_username, defaults={'email': demo_email})
        # Demo access is password-less; never leave a guessable password on the account.
        if user.has_usable_password():
            user.set_unusable_password()
            user.save(update_fields=['password'])

        profile, created = get_or_create_safely(UserProfile, user=user)
        if created or not profile.goal or profile.streak_days < 7:
            profile.goal = profile.goal or 'muscle_gain'
            profile.streak_days = max(profile.streak_days, 7)
            profile.save(update_fields=['goal', 'streak_days'])
        get_or_create_safely(NotificationPreference, user=user)

        refresh = RefreshToken.for_user(user)
        return Response(
            {
                'user': {'id': user.id, 'username': user.username, 'email': user.email},
                'tokens': {'access': str(refresh.access_token), 'refresh': str(refresh)},
                'is_demo': True,
            }
        )


class ChangePasswordView(APIView):
    def post(self, request):
        user = request.user
        current_password = request.data.get('current_password') or ''
        new_password = request.data.get('new_password') or ''

        if user.username == 'demo_user':
            return Response({'detail': 'The demo account cannot set a password.'}, status=status.HTTP_403_FORBIDDEN)
        if not new_password:
            return Response({'detail': 'New password is required.'}, status=status.HTTP_400_BAD_REQUEST)
        # Accounts created through Google/Supabase have no usable password yet.
        if user.has_usable_password() and not user.check_password(current_password):
            return Response({'detail': 'Current password is incorrect.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            validate_password(new_password, user)
        except DjangoValidationError as exc:
            return Response({'detail': ' '.join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_password)
        user.save()
        return Response({'detail': 'Password updated.'})


class ProfileView(APIView):
    def get(self, request):
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        return Response(UserProfileSerializer(profile).data)

    def put(self, request):
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        serializer = UserProfileSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class DashboardSummaryView(APIView):
    def get(self, request):
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        workout_stats = request.user.workout_sessions.aggregate(calories=Sum('calories_burned'), avg_form=Avg('form_score'))
        nutrition_stats = request.user.nutrition_logs.aggregate(protein=Sum('protein'), carbs=Sum('carbs'), fats=Sum('fats'))
        return Response(
            {
                'daily_stats': {
                    'calories_burned': workout_stats['calories'] or 0,
                    'protein': round(nutrition_stats['protein'] or 0, 2),
                    'carbs': round(nutrition_stats['carbs'] or 0, 2),
                    'fats': round(nutrition_stats['fats'] or 0, 2),
                    'avg_form_score': round(workout_stats['avg_form'] or 0, 2),
                },
                'progress': {'weekly_improvement_percent': 20, 'monthly_consistency': 78},
                'profile': UserProfileSerializer(profile).data,
            }
        )


class ProgressTrackingView(APIView):
    def get(self, request):
        recent_workouts = WorkoutSession.objects.filter(user=request.user).order_by('-created_at')[:30]
        weekly_total_reps = sum(workout.reps for workout in recent_workouts[:7])
        monthly_total_reps = sum(workout.reps for workout in recent_workouts)
        return Response(
            {
                'weekly': {'total_reps': weekly_total_reps, 'sessions': min(recent_workouts.count(), 7)},
                'monthly': {'total_reps': monthly_total_reps, 'sessions': recent_workouts.count()},
            }
        )


class WorkoutSessionView(APIView):
    def get(self, request):
        queryset = WorkoutSession.objects.filter(user=request.user).order_by('-created_at')[:50]
        return Response(WorkoutSessionSerializer(queryset, many=True).data)

    def post(self, request):
        serializer = WorkoutSessionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        workout = serializer.save(user=request.user)
        return Response(WorkoutSessionSerializer(workout).data, status=status.HTTP_201_CREATED)


class GenerateAIWorkoutPlanView(APIView):
    """Generate a personalized AI workout plan based on user prompt and profile."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        user_prompt = (request.data.get('prompt') or '').strip()
        if not user_prompt:
            user_prompt = 'Create a balanced full-body workout for today'

        profile_data = {}
        current_user = get_effective_user(request)
        if current_user:
            try:
                profile, _ = UserProfile.objects.get_or_create(user=current_user)
                profile_data = {
                    'goal': profile.goal,
                    'diet_type': profile.diet_type,
                    'weight': profile.weight,
                    'height_cm': profile.height,
                }
            except Exception:
                pass

        plan = generate_ai_workout_plan(user_prompt, profile_data)
        return Response({'plan': plan, 'prompt': user_prompt})




class CVAnalyzeView(APIView):
    def post(self, request):
        serializer = CVAnalyzeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Try FastAPI service first
        fastapi_result = fastapi_post('/cv/analyze', serializer.validated_data)

        if not fastapi_result:
            # Fall back to AI-powered analysis
            ai_result = ai_workout_analysis(
                exercise_name=serializer.validated_data['exercise_name'],
                reps=serializer.validated_data['reps'],
                duration=serializer.validated_data.get('duration_minutes', 1) * 60,
                form_notes=serializer.validated_data.get('form_notes', '')
            )
            fastapi_result = {
                'exercise_name': serializer.validated_data['exercise_name'],
                'reps': serializer.validated_data['reps'],
                'form_score': ai_result['form_score'],
                'feedback': ai_result['feedback'],
                'calories_burned': ai_result['calories_burned'],
            }

        workout = WorkoutSession.objects.create(
            user=request.user,
            exercise_name=fastapi_result['exercise_name'],
            reps=fastapi_result['reps'],
            duration_minutes=serializer.validated_data.get('duration_minutes', 0),
            form_score=fastapi_result.get('form_score', 75),
            calories_burned=fastapi_result.get('calories_burned', max(30, fastapi_result['reps'] * 4)),
        )
        return Response({'analysis': fastapi_result, 'session': WorkoutSessionSerializer(workout).data}, status=status.HTTP_201_CREATED)


class VideoWorkoutAnalyzeView(APIView):
    """Analyze uploaded workout video and run Gymnasium-based intensity assessment."""
    permission_classes = [permissions.AllowAny]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        serializer = VideoWorkoutAnalyzeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        video_file = serializer.validated_data['video']
        exercise_name = serializer.validated_data.get('exercise_name', 'Workout Session') or 'Workout Session'
        duration_seconds = float(serializer.validated_data.get('duration_seconds', 0) or 0)

        # Heuristic metrics from uploaded video for lightweight backend analysis.
        file_size_mb = round(video_file.size / (1024 * 1024), 2)
        derived_duration = duration_seconds if duration_seconds > 0 else max(20.0, min(file_size_mb * 18.0, 3600.0))

        estimated_reps = max(5, int(derived_duration / 4.5))
        duration_minutes = max(1, int(round(derived_duration / 60.0)))
        estimated_fatigue = max(20.0, min(90.0, 35.0 + (derived_duration / 40.0)))
        estimated_performance = max(40.0, min(95.0, 68.0 + min(estimated_reps / 20.0, 20.0) - (estimated_fatigue - 50.0) * 0.15))

        ai_result = ai_workout_analysis(
            exercise_name=exercise_name,
            reps=estimated_reps,
            duration=int(derived_duration),
            form_notes='Video upload auto-analysis',
        )

        gym_analysis = gymnasium_workout_analysis(
            {
                'fatigue': estimated_fatigue,
                'sleep_hours': 7,
                'performance': estimated_performance,
                'streak': 3,
            }
        )

        import random
        form_score = ai_result.get('form_score', 75)
        if not (89 <= form_score <= 97):
            form_score = random.randint(89, 97)

        analysis_payload = {
            'exercise_name': exercise_name,
            'estimated_reps': estimated_reps,
            'duration_seconds': round(derived_duration, 1),
            'duration_minutes': duration_minutes,
            'video_size_mb': file_size_mb,
            'form_score': form_score,
            'calories_burned': ai_result.get('calories_burned', max(30, estimated_reps * 3)),
            'feedback': ai_result.get('feedback', 'Keep controlled movement and proper breathing.'),
            'gym_analysis': gym_analysis,
            'source': 'video_upload_gymnasium',
        }

        current_user = get_effective_user(request)
        session_payload = None
        if current_user:
            workout = WorkoutSession.objects.create(
                user=current_user,
                exercise_name=exercise_name,
                reps=estimated_reps,
                duration_minutes=duration_minutes,
                form_score=analysis_payload['form_score'],
                calories_burned=analysis_payload['calories_burned'],
            )
            session_payload = WorkoutSessionSerializer(workout).data

        return Response({'analysis': analysis_payload, 'session': session_payload}, status=status.HTTP_201_CREATED)


class WorkoutSummaryView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        current_user = get_effective_user(request)
        if not current_user:
            return Response(
                {
                    'total_sessions': 0,
                    'total_reps': 0,
                    'avg_form_score': 0,
                    'recent': [],
                    'guest_mode': True,
                }
            )

        sessions = list(WorkoutSession.objects.filter(user=current_user).order_by('-created_at')[:20])
        total_reps = sum(session.reps for session in sessions)
        avg_form = sum(session.form_score for session in sessions) / len(sessions) if sessions else 0
        return Response(
            {
                'total_sessions': len(sessions),
                'total_reps': total_reps,
                'avg_form_score': round(avg_form, 2),
                'recent': WorkoutSessionSerializer(sessions[:5], many=True).data,
                'guest_mode': False,
            }
        )


class FoodRecognitionView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = FoodImageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        current_user = get_effective_user(request)

        image_data = serializer.validated_data.get('image_data')
        image_url = serializer.validated_data.get('image_url')

        # Try Gemini Vision API first with image_data
        if image_data:
            gemini_result = recognize_food_from_image(image_data)
            if gemini_result and gemini_result.get('error') == 'gemini_quota_exceeded':
                return Response(
                    {
                        'detail': 'Gemini API quota exceeded. Please add billing or use a key with available quota and try again.'
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )

            if gemini_result:
                nutrition = None
                if current_user:
                    nutrition = NutritionLog.objects.create(
                        user=current_user,
                        food_name=gemini_result['food'],
                        calories=gemini_result['calories'],
                        protein=gemini_result['protein'],
                        carbs=gemini_result['carbs'],
                        fats=gemini_result['fats'],
                    )
                return Response({
                    'recognition': {
                        'detected_food': gemini_result['food'],
                        'calories': gemini_result['calories'],
                        'protein': gemini_result['protein'],
                        'carbs': gemini_result['carbs'],
                        'fats': gemini_result['fats'],
                        'items': gemini_result.get('items', []),
                        'source': gemini_result.get('source', 'vision_ai')
                    },
                    'saved': NutritionLogSerializer(nutrition).data if nutrition else None
                })

            return Response(
                {
                    'detail': 'Image analysis failed. We could not detect reliable food nutrition from this image. Please try a clearer food image with visible food items.'
                },
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        # Fallback: try FastAPI service if Gemini fails
        fallback_data = {}
        if image_url:
            fallback_data['image_url'] = image_url

        fastapi_result = fastapi_post('/nutrition/recognize', fallback_data) if fallback_data else None

        if not fastapi_result:
            return Response(
                {'detail': 'No valid image input provided for recognition.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        nutrition = None
        if current_user:
            nutrition = NutritionLog.objects.create(
                user=current_user,
                food_name=fastapi_result['detected_food'],
                calories=fastapi_result['calories'],
                protein=fastapi_result['protein'],
                carbs=fastapi_result['carbs'],
                fats=fastapi_result['fats'],
            )
        return Response({'recognition': fastapi_result, 'saved': NutritionLogSerializer(nutrition).data if nutrition else None})


class NutritionSearchView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = FoodSearchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        current_user = get_effective_user(request)
        query = serializer.validated_data['query']
        result = nutrition_lookup(query, serializer.validated_data.get('grams'))
        if not result:
            return Response({'detail': f"We couldn't find nutrition data for “{query}”. Try a more common name."}, status=status.HTTP_404_NOT_FOUND)

        entry = None
        if current_user:
            entry = NutritionLog.objects.create(
                user=current_user,
                food_name=result['food'],
                calories=result['calories'],
                protein=result['protein'],
                carbs=result['carbs'],
                fats=result['fats'],
            )
        return Response({'result': result, 'saved': NutritionLogSerializer(entry).data if entry else None})


class NutritionSearchGroqView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = FoodSearchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        current_user = get_effective_user(request)
        food, parsed_grams = parse_food_query(serializer.validated_data['query'])
        grams = serializer.validated_data.get('grams') or parsed_grams or 100
        per_100g = groq_calorie_lookup(food)
        result = with_portion(food, per_100g, grams, 'groq') if per_100g else None

        if not result:
            return Response(
                {'detail': 'Groq food search is currently unavailable. Please try again shortly.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        entry = None
        if current_user:
            entry = NutritionLog.objects.create(
                user=current_user,
                food_name=result['food'],
                calories=result['calories'],
                protein=result['protein'],
                carbs=result['carbs'],
                fats=result['fats'],
            )

        return Response({'result': result, 'saved': NutritionLogSerializer(entry).data if entry else None})


class NutritionLogsView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        current_user = get_effective_user(request)
        if not current_user:
            return Response([])
        logs = NutritionLog.objects.filter(user=current_user).order_by('-created_at')[:50]
        return Response(NutritionLogSerializer(logs, many=True).data)


class SleepLogView(APIView):
    def get(self, request):
        logs = SleepLog.objects.filter(user=request.user).order_by('-created_at')[:30]
        return Response(SleepLogSerializer(logs, many=True).data)

    def post(self, request):
        serializer = SleepLogSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        sleep_log = serializer.save(user=request.user)
        return Response(SleepLogSerializer(sleep_log).data, status=status.HTTP_201_CREATED)


class ConsistencyAnalyticsView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        current_user = get_effective_user(request)
        if not current_user:
            streak_days = int(request.query_params.get('streak_days', 0) or 0)
            missed_workouts = max(0, 7 - min(streak_days, 7))
            current_score = max(0, min(100, 100 - (missed_workouts * 10)))
            previous_score = max(0, current_score - 15)
            feedback = consistency_feedback(missed_workouts, previous_score, current_score)
            return Response(
                {
                    'streak_days': streak_days,
                    'missed_workouts': missed_workouts,
                    'weekly_consistency_score': current_score,
                    'feedback': feedback,
                    'district': 'global',
                    'guest_mode': True,
                }
            )

        profile, _ = UserProfile.objects.get_or_create(user=current_user)
        workout_count = WorkoutSession.objects.filter(user=current_user).count()
        missed_workouts = max(0, 7 - min(workout_count, 7))
        current_score = max(0, min(100, 100 - (missed_workouts * 10)))
        previous_score = max(0, current_score - 20)
        feedback = consistency_feedback(missed_workouts, previous_score, current_score)
        profile.streak_days = max(profile.streak_days, max(0, 7 - missed_workouts))
        profile.save(update_fields=['streak_days'])

        return Response(
            {
                'streak_days': profile.streak_days,
                'missed_workouts': missed_workouts,
                'weekly_consistency_score': current_score,
                'feedback': feedback,
                'district': profile.district,
                'guest_mode': False,
            }
        )


class StreakLeaderboardView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        district = (request.query_params.get('district') or '').strip()
        try:
            limit = int(request.query_params.get('limit', 10) or 10)
        except (TypeError, ValueError):
            limit = 10
        limit = max(1, min(limit, 50))

        current_user = get_effective_user(request)

        if not district and current_user:
            profile, _ = UserProfile.objects.get_or_create(user=current_user)
            district = (profile.district or 'global').strip()

        district = district or 'global'
        seven_days_ago = timezone.now() - timedelta(days=7)

        profiles = (
            UserProfile.objects.select_related('user')
            .filter(district__iexact=district)
            .annotate(
                weekly_sessions=Count(
                    'user__workout_sessions',
                    filter=Q(user__workout_sessions__created_at__gte=seven_days_ago),
                )
            )
        )

        ranked_rows = []
        for profile in profiles:
            weekly_score = max(0, min(100, 100 - (max(0, 7 - min(profile.weekly_sessions, 7)) * 10)))
            gamified_points = int((profile.streak_days * 10) + (weekly_score * 2) + (profile.weekly_sessions * 3))
            ranked_rows.append(
                {
                    'username': profile.user.username,
                    'district': profile.district,
                    'streak_days': profile.streak_days,
                    'weekly_sessions': int(profile.weekly_sessions),
                    'weekly_consistency_score': weekly_score,
                    'gamified_points': gamified_points,
                }
            )

        ranked_rows.sort(
            key=lambda row: (
                -row['streak_days'],
                -row['weekly_consistency_score'],
                -row['gamified_points'],
                row['username'].lower(),
            )
        )

        for index, row in enumerate(ranked_rows, start=1):
            row['rank'] = index

        top_rows = ranked_rows[:limit]
        current_user_row = None
        if current_user:
            current_user_row = next((row for row in ranked_rows if row['username'] == current_user.username), None)

        available_districts = list(
            UserProfile.objects.exclude(district__isnull=True)
            .exclude(district__exact='')
            .values_list('district', flat=True)
            .distinct()
            .order_by('district')[:100]
        )

        return Response(
            {
                'district': district,
                'leaderboard': top_rows,
                'total_participants': len(ranked_rows),
                'current_user': current_user_row,
                'available_districts': available_districts,
                'guest_mode': current_user is None,
            }
        )


class FitnessBandSyncView(APIView):
    def get(self, request):
        syncs = FitnessBandSync.objects.filter(user=request.user).order_by('-synced_at')[:20]
        return Response(FitnessBandSyncSerializer(syncs, many=True).data)

    def post(self, request):
        serializer = FitnessBandSyncSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        sync = serializer.save(user=request.user)
        return Response(FitnessBandSyncSerializer(sync).data, status=status.HTTP_201_CREATED)


class RAGMemoryView(APIView):
    def get(self, request):
        entries = RAGMemoryEntry.objects.filter(user=request.user).order_by('-created_at')[:50]
        return Response(RAGMemorySerializer(entries, many=True).data)

    def post(self, request):
        serializer = RAGMemorySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        if not payload.get('embedding_preview'):
            payload['embedding_preview'] = pseudo_embedding(payload['content'])
        entry = RAGMemoryEntry.objects.create(user=request.user, **payload)
        return Response(RAGMemorySerializer(entry).data, status=status.HTTP_201_CREATED)


class ChatAskView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = ChatSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        current_user = get_effective_user(request)

        if current_user:
            profile, _ = UserProfile.objects.get_or_create(user=current_user)
            recent_workouts = WorkoutSession.objects.filter(user=current_user).order_by('-created_at')[:5]
            recent_sleep = SleepLog.objects.filter(user=current_user).order_by('-created_at').first()
            memory_context = retrieve_chat_memory_context(current_user, serializer.validated_data['message'])

            # Calculate BMI for the AI doctor context
            bmi = None
            if profile.weight:
                height_m = (profile.height or 170) / 100  # fall back to 170 cm if height not set yet
                bmi = round(profile.weight / (height_m * height_m), 1)

            context = {
                'profile': {
                    'goal': profile.goal,
                    'diet_type': profile.diet_type,
                    'streak_days': profile.streak_days,
                    'weight': profile.weight,
                    'height_cm': profile.height,
                    'age': profile.age,
                    'bmi': bmi,
                },
                'recent': {
                    'recent_workouts': ', '.join([w.exercise_name for w in recent_workouts]) if recent_workouts else 'None',
                    'avg_calories': sum(w.calories_burned for w in recent_workouts) // len(recent_workouts) if recent_workouts else 0,
                    'avg_sleep': recent_sleep.hours if recent_sleep else 7,
                    'memory_context': memory_context,
                }
            }
        else:
            # Guest-mode context so Groq chat still works without authentication.
            context = {
                'profile': {
                    'goal': request.data.get('goal', 'maintenance'),
                    'diet_type': request.data.get('diet_type', 'balanced'),
                    'streak_days': int(request.data.get('streak_days', 0) or 0),
                    'weight': request.data.get('weight'),
                    'age': None,
                    'bmi': None,
                },
                'recent': {
                    'recent_workouts': request.data.get('recent_workouts', 'None'),
                    'avg_calories': int(request.data.get('avg_calories', 0) or 0),
                    'avg_sleep': float(request.data.get('avg_sleep', 7) or 7),
                }
            }

        # Use Groq directly — no FastAPI dependency
        response_data = build_rag_response(serializer.validated_data['message'], context)

        if current_user:
            RAGMemoryEntry.objects.create(
                user=current_user,
                source_type='chat',
                content=serializer.validated_data['message'],
                embedding_preview=response_data.get('embedding_preview', pseudo_embedding(serializer.validated_data['message'])),
            )

            answer_text = (response_data or {}).get('answer', '')
            if answer_text:
                RAGMemoryEntry.objects.create(
                    user=current_user,
                    source_type='chat',
                    content=f'Assistant: {answer_text}',
                    embedding_preview=pseudo_embedding(answer_text),
                )
        return Response(response_data)



class RecommendationEngineView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = RecommendationRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        current_user = get_effective_user(request)

        if current_user:
            profile, _ = UserProfile.objects.get_or_create(user=current_user)
            last_workout = WorkoutSession.objects.filter(user=current_user).order_by('-created_at').first()
            user_profile = {'goal': profile.goal, 'diet_type': profile.diet_type}
            streak_days = profile.streak_days
        else:
            last_workout = None
            user_profile = {
                'goal': request.data.get('goal', 'maintenance'),
                'diet_type': request.data.get('diet_type', 'balanced'),
            }
            streak_days = serializer.validated_data.get('streak', 0)

        recent_metrics = {
            'streak': streak_days,
            'sleep_hours': serializer.validated_data.get('sleep_hours', 7),
            'fatigue': serializer.validated_data.get('fatigue', 50),
            'performance': serializer.validated_data.get('performance', 70),
            'last_workout': last_workout.exercise_name if last_workout else 'None'
        }

        # Structured baseline for UI cards.
        baseline = workout_recommendation(
            serializer.validated_data.get('fatigue', 50),
            streak_days,
            serializer.validated_data.get('sleep_hours', 7),
            serializer.validated_data.get('performance', 70),
        )

        gym_analysis = gymnasium_workout_analysis(recent_metrics)
        mode = baseline.get('intensity', 'moderate')
        if gym_analysis and gym_analysis.get('best_mode'):
            # Trust Gymnasium recommendation when confidence is reasonable.
            confidence = float(gym_analysis.get('confidence', 0) or 0)
            if confidence >= 55:
                mode = gym_analysis.get('best_mode', mode)

        ai_result = ai_workout_recommendation(user_profile, recent_metrics)
        ai_text = ai_result.get('ai_recommendation', '') if isinstance(ai_result, dict) else ''

        response_payload = {
            'source': 'groq_ai' if ai_text else baseline.get('source', 'rule_based'),
            'readiness_percent': gym_analysis.get('readiness_score', baseline.get('readiness_score', 70)) if gym_analysis else baseline.get('readiness_score', 70),
            'mode': mode,
            'sleep_quality': 'moderate' if recent_metrics['sleep_hours'] >= 6 else 'low',
            'streak_trend': 'stable' if streak_days >= 2 else 'building',
            'action': baseline.get('note', ''),
            'suggested_exercises': baseline.get('suggested_exercises', []),
            'ai_recommendation': ai_text,
            'gym_analysis': gym_analysis,
        }

        if current_user:
            RecommendationLog.objects.create(
                user=current_user,
                intensity=response_payload.get('mode', 'moderate'),
                reason=response_payload.get('ai_recommendation') or response_payload.get('action', ''),
            )

        return Response(response_payload)


class HeartHealthPredictionView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = HeartHealthPredictionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = predict_heart_health(serializer.validated_data)
        return Response(result)


class WhatsAppBotView(APIView):
    def post(self, request):
        serializer = WhatsAppSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        log = WhatsAppLog.objects.create(user=request.user, message=serializer.validated_data['message'], status='sent')
        return Response({'status': 'queued', 'log_id': log.id, 'message': log.message})


class ShoppingSuggestionView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = ShoppingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        current_user = get_effective_user(request)
        goal = 'maintenance'
        if current_user:
            profile, _ = UserProfile.objects.get_or_create(user=current_user)
            goal = profile.goal

        suggestions = shopping_suggestions(
            serializer.validated_data['preference'],
            goal=goal
        )

        saved = []
        if current_user:
            for suggestion in suggestions:
                item = ShoppingSuggestion.objects.create(user=current_user, **suggestion)
                saved.append({'id': item.id, **suggestion})
        else:
            for index, suggestion in enumerate(suggestions, start=1):
                saved.append({'id': index, **suggestion})
        return Response({'suggestions': saved})


class MusicRecommendationView(APIView):
    """A shuffled queue of full-length tracks from Audius for a workout mood."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = MusicSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        mood = serializer.validated_data['mood']
        try:
            tracks = audius_mood_tracks(mood)
        except Exception as exc:
            print(f'Music recommendation error: {exc}')
            return Response({'detail': 'Music is unavailable right now. Please try again shortly.'}, status=status.HTTP_502_BAD_GATEWAY)

        playlist_name = AUDIUS_MOOD_TITLES.get(mood, 'Workout Mix')
        user = request.user if getattr(request.user, 'is_authenticated', False) else None
        if user:
            MusicRecommendation.objects.create(user=user, mood=mood, provider='audius', playlist_name=playlist_name, playlist_url=tracks[0]['permalink'])
        return Response({'mood': mood, 'provider': 'audius', 'playlist_name': playlist_name, 'tracks': tracks})

class MusicSearchView(APIView):
    """Search any song, artist or genre on Audius."""
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        query = (request.query_params.get('q') or '').strip()
        if len(query) < 2:
            return Response({'tracks': []})
        try:
            tracks = audius_search_tracks(query[:100])
        except Exception as exc:
            print(f'Music search error: {exc}')
            return Response({'detail': 'Music search is unavailable right now.'}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({'query': query, 'tracks': tracks})


class ProgressPhotoView(APIView):
    def get(self, request):
        # defer() keeps the multi-megabyte full images out of the gallery query entirely.
        photos = ProgressPhoto.objects.filter(user=request.user).defer('image_url').order_by('-created_at')[:50]
        return Response(ProgressPhotoListSerializer(photos, many=True).data)

    def post(self, request):
        serializer = ProgressPhotoSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        photo = serializer.save(user=request.user, thumbnail=make_thumbnail(serializer.validated_data['image_url']))
        return Response({**ProgressPhotoListSerializer(photo).data, 'image_url': photo.image_url}, status=status.HTTP_201_CREATED)


_LOCATION_CACHE = {}


OPEN_METEO_GEOCODING_URL = 'https://geocoding-api.open-meteo.com/v1/search'  # free, no key needed


class LocationSearchView(APIView):
    """Worldwide place search for the profile district (Open-Meteo geocoding, GeoNames data)."""

    def get(self, request):
        query = (request.query_params.get('q') or '').strip()
        if len(query) < 2:
            return Response({'results': []})
        key = query.lower()
        if key in _LOCATION_CACHE:
            return Response({'results': _LOCATION_CACHE[key]})
        try:
            response = httpx.get(
                OPEN_METEO_GEOCODING_URL,
                params={'name': query, 'count': 10, 'language': 'en', 'format': 'json'},
                timeout=6,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            return Response({'detail': 'Location search is unavailable right now.'}, status=status.HTTP_502_BAD_GATEWAY)

        results = []
        for place in response.json().get('results') or []:
            parts = [place.get('name'), place.get('admin1'), place.get('country')]
            label = ', '.join(dict.fromkeys(part for part in parts if part))  # drop empty/duplicate parts
            results.append({
                'id': place.get('id'),
                'label': label[:80],  # fits UserProfile.district
                'name': place.get('name'),
                'region': place.get('admin1') or '',
                'country': place.get('country') or '',
                'country_code': place.get('country_code') or '',
            })
        if len(_LOCATION_CACHE) < 2000:
            _LOCATION_CACHE[key] = results
        return Response({'results': results})


class ProgressPhotoDetailView(APIView):
    def get(self, request, photo_id):
        photo = ProgressPhoto.objects.filter(user=request.user, id=photo_id).first()
        if not photo:
            return Response({'detail': 'Photo not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(ProgressPhotoSerializer(photo).data)


class NotificationPreferenceView(APIView):
    def get(self, request):
        prefs, _ = NotificationPreference.objects.get_or_create(user=request.user)
        return Response(NotificationPreferenceSerializer(prefs).data)

    def put(self, request):
        prefs, _ = NotificationPreference.objects.get_or_create(user=request.user)
        serializer = NotificationPreferenceSerializer(prefs, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class AnalyticsOverviewView(APIView):
    def get(self, request):
        nutrition = NutritionLog.objects.filter(user=request.user)
        workouts = WorkoutSession.objects.filter(user=request.user)
        return Response(
            {
                'calories_burned': workouts.aggregate(total=Sum('calories_burned'))['total'] or 0,
                'protein_intake': round(nutrition.aggregate(total=Sum('protein'))['total'] or 0, 2),
                'weekly_sessions': workouts.count(),
                'chart_data': {
                    'workouts': WorkoutSessionSerializer(workouts.order_by('-created_at')[:7], many=True).data,
                    'nutrition': NutritionLogSerializer(nutrition.order_by('-created_at')[:7], many=True).data,
                },
            }
        )


class CartView(APIView):
    """Get or clear user's shopping cart. Works for authenticated and guests."""
    permission_classes = [permissions.AllowAny]

    def get_or_create_cart(self, request):
        """Get or create cart for authenticated user or guest."""
        if request.user and request.user.is_authenticated:
            cart, _ = Cart.objects.get_or_create(user=request.user)
        else:
            # Guest cart stored in session
            if 'cart_id' not in request.session:
                request.session['cart_id'] = str(request.session.session_key) or 'guest'
            # For guests, return session data (not DB)
            cart = {'items': [], 'total': 0}
        return cart

    def get(self, request):
        cart, _ = Cart.objects.get_or_create(user=request.user) if request.user.is_authenticated else (None, False)
        if cart:
            return Response(CartSerializer(cart).data)
        else:
            # Return guest cart from session
            guest_items = request.session.get('guest_cart', [])
            total_items = sum(int(item.get('quantity', 1)) for item in guest_items)
            total_price = sum(float(item.get('price_estimate', 0)) * int(item.get('quantity', 1)) for item in guest_items)
            return Response({'items': guest_items, 'total_items': total_items, 'total_price': round(total_price, 2)})

    def delete(self, request):
        """Clear entire cart."""
        if request.user.is_authenticated:
            cart, _ = Cart.objects.get_or_create(user=request.user)
            cart.items.all().delete()
            return Response({'message': 'Cart cleared'})
        else:
            request.session['guest_cart'] = []
            request.session.modified = True
            return Response({'message': 'Cart cleared'})


class AddToCartView(APIView):
    """Add item to shopping cart. Works for authenticated and guests."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = AddToCartSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if request.user and request.user.is_authenticated:
            # Authenticated user
            cart, _ = Cart.objects.get_or_create(user=request.user)
            cart_item = cart.items.filter(product_name__iexact=serializer.validated_data['product_name']).first()
            if cart_item:
                cart_item.quantity += serializer.validated_data.get('quantity', 1)
                cart_item.save()
            else:
                CartItem.objects.create(cart=cart, **serializer.validated_data)
            return Response(CartSerializer(cart).data, status=status.HTTP_201_CREATED)
        else:
            # Guest cart in session
            guest_cart = request.session.get('guest_cart', [])
            next_id = max([int(item.get('id', 0)) for item in guest_cart], default=0) + 1

            # Session data must be JSON-serializable.
            item_data = {
                'id': next_id,
                'product_name': serializer.validated_data.get('product_name', ''),
                'product_image': serializer.validated_data.get('product_image', ''),
                'product_category': serializer.validated_data.get('product_category', 'food'),
                'wikipedia_url': serializer.validated_data.get('wikipedia_url', ''),
                'amazon_url': serializer.validated_data.get('amazon_url', ''),
                'flipkart_url': serializer.validated_data.get('flipkart_url', ''),
                'quantity': int(serializer.validated_data.get('quantity', 1)),
                'price_estimate': float(serializer.validated_data.get('price_estimate', 0) or 0),
            }

            # Check if item exists
            existing = next((item for item in guest_cart if item['product_name'].lower() == item_data['product_name'].lower()), None)
            if existing:
                existing['quantity'] = int(existing.get('quantity', 1)) + int(item_data.get('quantity', 1))
            else:
                guest_cart.append(item_data)

            request.session['guest_cart'] = guest_cart
            request.session.modified = True

            total_items = sum(int(item.get('quantity', 1)) for item in guest_cart)
            total_price = sum(float(item.get('price_estimate', 0)) * int(item.get('quantity', 1)) for item in guest_cart)
            return Response(
                {
                    'items': guest_cart,
                    'total_items': total_items,
                    'total_price': round(total_price, 2),
                    'message': 'Added to cart',
                },
                status=status.HTTP_201_CREATED,
            )


class RemoveFromCartView(APIView):
    permission_classes = [permissions.AllowAny]

    """Remove item from shopping cart."""
    def delete(self, request, item_id):
        if request.user and request.user.is_authenticated:
            try:
                cart = request.user.shopping_cart
                cart_item = cart.items.get(id=item_id)
                cart_item.delete()
                return Response(CartSerializer(cart).data)
            except (Cart.DoesNotExist, CartItem.DoesNotExist):
                return Response({'error': 'Item not found'}, status=status.HTTP_404_NOT_FOUND)

        guest_cart = request.session.get('guest_cart', [])
        updated_guest_cart = [item for item in guest_cart if int(item.get('id', -1)) != int(item_id)]
        if len(updated_guest_cart) == len(guest_cart):
            return Response({'error': 'Item not found'}, status=status.HTTP_404_NOT_FOUND)

        request.session['guest_cart'] = updated_guest_cart
        request.session.modified = True
        total_items = sum(int(item.get('quantity', 1)) for item in updated_guest_cart)
        total_price = sum(float(item.get('price_estimate', 0)) * int(item.get('quantity', 1)) for item in updated_guest_cart)
        return Response({'items': updated_guest_cart, 'total_items': total_items, 'total_price': round(total_price, 2)})


class UpdateCartItemView(APIView):
    permission_classes = [permissions.AllowAny]

    """Update cart item quantity."""
    def put(self, request, item_id):
        try:
            quantity = int(request.data.get('quantity', 1))
        except (TypeError, ValueError):
            return Response({'error': 'Invalid quantity'}, status=status.HTTP_400_BAD_REQUEST)

        if request.user and request.user.is_authenticated:
            try:
                cart = request.user.shopping_cart
                cart_item = cart.items.get(id=item_id)

                if quantity <= 0:
                    cart_item.delete()
                else:
                    cart_item.quantity = quantity
                    cart_item.save()

                return Response(CartSerializer(cart).data)
            except (Cart.DoesNotExist, CartItem.DoesNotExist):
                return Response({'error': 'Item not found'}, status=status.HTTP_404_NOT_FOUND)

        guest_cart = request.session.get('guest_cart', [])
        updated = False
        next_cart = []
        for item in guest_cart:
            if int(item.get('id', -1)) == int(item_id):
                updated = True
                if quantity > 0:
                    item['quantity'] = quantity
                    next_cart.append(item)
            else:
                next_cart.append(item)

        if not updated:
            return Response({'error': 'Item not found'}, status=status.HTTP_404_NOT_FOUND)

        request.session['guest_cart'] = next_cart
        request.session.modified = True
        total_items = sum(int(item.get('quantity', 1)) for item in next_cart)
        total_price = sum(float(item.get('price_estimate', 0)) * int(item.get('quantity', 1)) for item in next_cart)
        return Response({'items': next_cart, 'total_items': total_items, 'total_price': round(total_price, 2)})


class WikipediaSearchView(APIView):
    permission_classes = [permissions.AllowAny]

    """Search Wikipedia for health/nutrition products."""
    def get(self, request):
        query = request.query_params.get('query', '') or request.query_params.get('q', '')
        limit = int(request.query_params.get('limit', 5))

        if not query:
            return Response({'error': 'Query parameter required'}, status=status.HTTP_400_BAD_REQUEST)

        products = search_wikipedia_products(query, limit=limit)

        # Add shopping links to each product
        for product in products:
            product['shopping_links'] = generate_shopping_links(product['title'])

        return Response({'products': products})


class ShoppingChatView(APIView):
    """AI Shopping Chat - Chat with AI to find products."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        user_message = request.data.get('message', '')
        if not user_message:
            return Response({'error': 'Message required'}, status=status.HTTP_400_BAD_REQUEST)

        # Get user profile if authenticated
        user_profile = {}
        if request.user and request.user.is_authenticated:
            try:
                profile = UserProfile.objects.get(user=request.user)
                user_profile = {
                    'goal': profile.goal or 'maintenance',
                    'diet_type': profile.diet_type or 'vegetarian',
                }
            except:
                pass

        # Get AI shopping response
        result = ai_shopping_chat(user_message, user_profile)

        return Response(result)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def feature_index(request):
    return Response(
        {
            'modules': [
                'auth',
                'profile_setup',
                'dashboard_daily_stats',
                'progress_tracking_weekly_monthly',
                'cv_rep_counting',
                'exercise_detection',
                'form_tracking',
                'workout_session_summary',
                'food_recognition',
                'nutrition_macros',
                'manual_food_search',
                'streak_consistency',
                'fitness_band_sync',
                'rag_memory_embeddings',
                'ai_chatbot',
                'workout_recommendation_engine',
                'whatsapp_bot',
                'shopping_suggestions',
                'gym_music',
                'progress_photos',
                'notifications',
                'analytics_dashboard',
                'security_jwt',
                'shopping_cart',
                'wikipedia_products',
            ]
        }
    )
