import '../../../core/api/api_client.dart';
import '../../../core/api/api_exception.dart';

class Specialist {
  final String id;
  final String name;
  final String spec;
  final String bio;
  final String price;
  final double? priceUsdPerHour;
  final int? experienceYears;
  final String image;
  final double rating;
  final List<String> categories;

  Specialist({
    required this.id,
    required this.name,
    required this.spec,
    required this.bio,
    required this.price,
    this.priceUsdPerHour,
    this.experienceYears,
    required this.image,
    required this.rating,
    required this.categories,
  });

  factory Specialist.fromJson(Map<String, dynamic> json) {
    final rawMinorPrice = json['hourly_price_minor'];
    final priceUsdPerHour =
        json['currency'] == 'USD' && rawMinorPrice is int && rawMinorPrice > 0
        ? rawMinorPrice / 100
        : null;
    final rawExperience = json['experience_years'] ?? json['experience'];
    return Specialist(
      id: json['id']?.toString() ?? '',
      name: [json['first_name'], json['last_name']]
          .where((part) => part != null && part.toString().trim().isNotEmpty)
          .join(' '),
      spec: json['specialization']?.toString() ?? 'Психолог',
      bio: json['bio'] ?? '',
      price: priceUsdPerHour == null
          ? '—'
          : '\$${priceUsdPerHour.toStringAsFixed(2)} / час',
      priceUsdPerHour: priceUsdPerHour,
      experienceYears: rawExperience is num
          ? rawExperience.toInt()
          : int.tryParse(rawExperience?.toString() ?? ''),
      image:
          (json['photo_url'] ?? json['avatar_url'] ?? json['image_url'] ?? '')
              .toString(),
      rating: (json['average_rating'] as num?)?.toDouble() ?? 0,
      categories: const ['Все'],
    );
  }
}

class SpecialistRepository {
  final ApiClient _apiClient;

  // Исправлено: требуем ApiClient извне, не создаем его по умолчанию без параметров
  SpecialistRepository({required ApiClient apiClient}) : _apiClient = apiClient;

  Future<List<Specialist>> fetchSpecialists() async {
    return apiGuard(() async {
      final response = await _apiClient.dio.get('/psychologists');
      final data = response.data;
      if (data is! List)
        throw const FormatException('Ожидался список психологов от API');
      return data
          .map(
            (item) =>
                Specialist.fromJson(Map<String, dynamic>.from(item as Map)),
          )
          .toList();
    });
  }
}
