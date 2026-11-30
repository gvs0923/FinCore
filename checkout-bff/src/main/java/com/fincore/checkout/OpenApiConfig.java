package com.fincore.checkout;

import io.swagger.v3.oas.models.media.Schema;
import org.springdoc.core.customizers.OpenApiCustomizer;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

import java.util.List;
import java.util.Set;

@Configuration
public class OpenApiConfig {

    /**
     * springdoc renders a nullable object property as {"type":"null","$ref":...}; a $ref's siblings are
     * ignored by generators, so the TypeScript type would claim it is never null. Rewrite to oneOf.
     */
    @Bean
    OpenApiCustomizer nullableRefs() {
        return api -> {
            if (api.getComponents() == null || api.getComponents().getSchemas() == null) return;
            api.getComponents().getSchemas().values().forEach(schema -> {
                if (schema.getProperties() == null) return;
                schema.getProperties().replaceAll((name, p) -> {
                    Schema<?> property = (Schema<?>) p;
                    if (property.get$ref() == null || property.getTypes() == null
                            || !property.getTypes().contains("null")) return property;
                    return new Schema<>().oneOf(List.of(
                            new Schema<>().$ref(property.get$ref()), new Schema<>().types(Set.of("null"))));
                });
            });
        };
    }
}
