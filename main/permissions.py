from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

class IsAdmin(BasePermission):
    def has_permission(self, request, view):
        return bool(
            request.user and 
            request.user.is_authenticated and 
            (request.user.is_staff or request.user.is_superuser)
        )

@api_view(['POST'])
@permission_classes([IsAdmin])  # Checks user.is_superuser == True
def superuser_only_view(request):
    return Response({"message": "Welcome, admin!"})
