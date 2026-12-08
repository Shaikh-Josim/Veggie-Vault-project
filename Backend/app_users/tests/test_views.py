import logging
import copy
import re
from typing import cast
from unittest.mock import patch

from django.core import mail
from django.urls import reverse
from django.test import TestCase, override_settings
from rest_framework.response import Response
import rest_framework.status as status
from rest_framework.test import APIClient

from base.tasks import send_email_task
from app_users.models import User, Profile, Location
from base.tests.test_data import user1_data, user2_data, profile1_data, location1_data, location2_data, location3_data
from base.helpers  import pop_update_dict_data

logger = logging.getLogger("app_users")
# run test with
# python .\manage.py test <app-name>.<test-folder>.<test-file-name>
# $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest --debug-mode
class UserViewsTest(TestCase):

    refresh_token_data = {
        "refresh": ""
    }   


    def setUp(self):
        self.client = APIClient()
        self.setObjects()
        self.refresh_token, self.access_token = self.get_tokens()

    def get_tokens(self):
        url = reverse('login')
        response = cast(Response, self.client.post(url, user1_data))
        data = response.data or {}
        self.refresh_token_data["refresh"] = data['refresh']
        return data['refresh'], data['access'] 
        
    def setObjects(self):
        user = User.objects.create(**user1_data)
        l1, l2 = Location.objects.create(**location1_data), Location.objects.create(**location2_data)
        profile = Profile.objects.create( user=user, **profile1_data)
        profile.location.add(l1, l2)
        


    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest.test_create_users --debug-mode
    def test_create_users(self):
        logger.info("\n----------CREATE USER VIEW TEST----------")
        url = reverse('create-user')
        response = cast(Response, self.client.post(url, user2_data))
        data = response.data or {}
        print(f"response: {response}, data: {response.data}")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(data["message"], "New user created successfully")    
        print(' TEST PASSED SUCCESSFULLY!!')

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest.test_login --debug-mode
    def test_login(self):
        logger.info("\n----------LOGIN VIEW TEST----------")
        url = reverse('login')
        response = cast(Response, self.client.post(url, user1_data))
        data = response.data or {}
        print(f"response: {response}, data: {response.data}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(data.__contains__("access"))
        self.assertTrue(data.__contains__("refresh"))

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest.test_refersh_token_view --debug-mode
    def test_refersh_token_view(self):
        logger.info("\n----------REFRESH TOKEN VIEW TEST----------")
        url = reverse('refresh-token')
        response = cast(Response, self.client.post(url, self.refresh_token_data))
        data = response.data or {}
        print(f"response: {response}, data: {response.data}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(data.__contains__("access"))
        print(' TEST PASSED SUCCESSFULLY!!')

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest.test_list_user_view --debug-mode
    def test_list_user_view(self):
        logger.info("\n----------LIST USER VIEW TEST----------")
        url = reverse('list-profiles')
        response = cast(Response, self.client.get(url))
        data = response.data or {}
        print(f"response: {response}, data: {response.data}")
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(data[0].__contains__('email'))
        print(' TEST PASSED SUCCESSFULLY!!')

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest.test_change_password --debug-mode
    def test_change_password(self):
        logger.info("\n----------CHANGE PASSWORD VIEW TEST----------")
        print("entering into change password test")
        url = reverse('change-password')

        change_password_data = pop_update_dict_data(copy.deepcopy(user1_data), overrides= {'new_pass': 'abc67890'})
        response = cast(Response, self.client.post(url, data=change_password_data, HTTP_AUTHORIZATION="Bearer " + self.access_token))
        data  = response.data or {}
        print(f"response: {response}, data: {response.data}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(data["message"], 'Password Changed Successfully!')
        print(' TEST PASSED SUCCESSFULLY!!')
        

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest.test_forget_password --debug-mode
    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_forget_password(self):
        logger.info("\n----------FORGET PASSWORD VIEW TEST----------")
        url = reverse('forget-password')

        forget_password_data = pop_update_dict_data( copy.deepcopy(user1_data) , overrides={'password': 'abc67890'} )
        
        with patch("app_users.services.send_email_task.delay") as mock_delay:
            mock_delay.side_effect = lambda **kwargs: send_email_task.run(**kwargs)

            response = cast(Response, self.client.post(url, data=forget_password_data, HTTP_AUTHORIZATION="Bearer " + self.access_token))

        data = response.data or {}
        print(f"response: {response}, data: {response.data}")

        self.assertEqual(len(mail.outbox), 1)

        print(
            f"got mail: {len(mail.outbox)}\n"
            f"Email contents\n"
            f"subject: {mail.outbox[0].subject}\n"
            f"body: {mail.outbox[0].body}"
        )

        email = str(mail.outbox[0].body)
        matches = re.findall(r"\bverification code is\s+(\w+)", email, re.IGNORECASE)

        self.assertTrue(matches, "Verification code was not found in the email")
        forget_password_data["v_code"] = matches[0]
        response = cast(Response, self.client.post(url, data=forget_password_data, HTTP_AUTHORIZATION="Bearer " + self.access_token))
        data  = response.data or {}
        print(f"response: {response}, data:  {response.data}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(data["message"], 'Password is changed Successfully')
        print(' TEST PASSED SUCCESSFULLY!!')

    
    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest.test_profile_update --debug-mode
    def test_profile_update(self):
        logger.info("\n----------PROFILE UPDATE VIEW TEST----------")
        url = reverse('profile')


        response_get = cast(Response, self.client.get(url, HTTP_AUTHORIZATION="Bearer " + self.access_token))
        get_data  = response_get.data or {}
        print(f"response-get: {response_get}, data: {response_get.data}\n")

        profile_update_data = copy.deepcopy(profile1_data)  
        profile_update_data = pop_update_dict_data(profile_update_data, remove_keys=['lname', 'role', 'user_Img'], overrides= {'fname':'def', 'mobile_no': '1111122222'})
        
        response_put = cast(Response, self.client.put(url, data = profile_update_data, format = 'json', HTTP_AUTHORIZATION="Bearer " + self.access_token))
        put_data  = response_put.data or {}
        print(f"response-put: {response_put}, data: {response_put.data}")

        self.assertEqual(response_get.status_code, status.HTTP_200_OK)
        self.assertTrue(get_data.__contains__('email'))
        self.assertEqual(response_put.status_code, status.HTTP_200_OK)
        self.assertEqual(put_data["message"], 'Profile Updated Successfully!')
        print(' TEST PASSED SUCCESSFULLY!!')

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_users.tests.test_views.UserViewsTest.test_profile_location_crud --debug-mode
    def test_profile_location_crud(self):
        logger.info("\n----------PROFILE LOCATION CRUD VIEW TEST----------")
        url_update = reverse('profile-location-update'); url_create = reverse("profile-location-create")
        url_get = reverse("profile-locations"); url_delete = reverse('profile-location-delete')

        profile_location_update_data = {'old_location' : location1_data, 'new_location': location2_data}
        
        response_get = cast(Response, self.client.get(url_get, HTTP_AUTHORIZATION = 'Bearer '+ self.access_token))
        get_data  = response_get.data or {}
        print(f"response-get: {response_get}, data: {response_get.data}\n")

        response_put = cast(Response, self.client.put(url_update, data = profile_location_update_data, format = 'json' ,HTTP_AUTHORIZATION="Bearer " + self.access_token))
        put_data  = response_put.data or {}
        print(f"response-put: {response_put}, data: {response_put.data}\n")
        
        response_create = cast(Response, self.client.post(url_create, data = location3_data, format = 'json' ,HTTP_AUTHORIZATION="Bearer " + self.access_token))
        create_data  = response_create.data or {}
        print(f"response-create: {response_create}, data: {response_create.data}\n")

        response_delete = cast(Response, self.client.delete(url_delete, data = [location2_data], content_type='application/json' ,HTTP_AUTHORIZATION="Bearer " + self.access_token))
        delete_data  = response_delete.data or {}
        print(f"response-delete: {response_delete}, data: {response_delete.data}\n")

        self.assertEqual(response_get.status_code, status.HTTP_200_OK)
        self.assertEqual(response_create.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response_put.status_code, status.HTTP_200_OK)
        self.assertEqual(response_delete.status_code, status.HTTP_200_OK)
        self.assertTrue(get_data[0].__contains__('state'))
        self.assertEqual(put_data['message'], 'Location Updated Successfully!')
        self.assertEqual(create_data['message'], 'Location added successfully!')
        self.assertEqual(delete_data['message'], 'Locations deleted Successfully!')
        print(' TEST PASSED SUCCESSFULLY!!')
