import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:god_save_this_shit_app/core/api/api_client.dart';
import 'package:god_save_this_shit_app/core/auth/token_storage.dart';
import 'package:god_save_this_shit_app/screens/chat_screen.dart';

void main() {
  testWidgets('published recommendations remain in the patient chat tab', (
    tester,
  ) async {
    const recommendations = 'Опубликованные рекомендации';
    final dio = Dio(BaseOptions(baseUrl: 'https://oakle.test'));
    addTearDown(dio.close);
    var planStatus = 'paused';
    dio.interceptors.add(
      InterceptorsWrapper(
        onRequest: (request, handler) {
          final data = switch (request.path) {
            '/ai/conversations' => <Object>[],
            '/patient-assignments/my' => {
              'id': 'assignment-id',
              'latest_event': {'event_type': 'finished'},
            },
            '/ai/care-plans/assignment-id/patient' => {
              'event_type': planStatus,
              'patient_recommendations': recommendations,
            },
            _ => fail('Unexpected path: ${request.path}'),
          };
          handler.resolve(Response(requestOptions: request, data: data));
        },
      ),
    );

    await tester.pumpWidget(
      MaterialApp(
        home: ChatScreen(
          apiClient: ApiClient(tokenStorage: TokenStorage(), dioOverride: dio),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('План на паузе'), findsOneWidget);
    expect(find.text(recommendations), findsOneWidget);

    planStatus = 'completed';
    await tester.tap(find.byTooltip('Обновить'));
    await tester.pumpAndSettle();
    expect(find.text('План завершён'), findsOneWidget);
    expect(find.text(recommendations), findsOneWidget);
  });
}
